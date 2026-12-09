#!/usr/bin/env python3
"""Write terraform-kinds.json: for each Terraform resource type, the KRM kinds
that exist for it, from the operators' and our extension repositories' own
records. Nothing is mapped by hand here: a wrong or missing row is fixed in the
repository it comes from.

  python3 terraform_kinds.py --repos <folder holding the repositories> --kcc <k8s-config-connector checkout>

Sources:
  ack-extensions               docs/catalog-aws-types.csv, cloudcontrol/zz_generated.upjet.csv
  aso-extensions               docs/coverage/catalog-azure.csv, upjet-checks.csv, resources.csv (ARM types)
  config-connector-extensions  docs/coverage/upjet.csv, config/crds
  *-krm-extensions             zz_generated.report.md
  k8s-config-connector         config/servicemappings, config/crds
  and, for a type none of those names, the resource or kind named as the type
  is, then each extension repository's
  docs/coverage/inputs/terraform/terraform-resources.csv joined with resources.csv
Each of our repositories is read at its origin/main; the file records the commit.
"""

import argparse
import csv
import io
import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "terraform-kinds.json"
csv.field_size_limit(sys.maxsize)


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


class Map:
    def __init__(self):
        self.types, self.arm, self.not_resources, self.pins = {}, {}, set(), {}

    def add(self, table, key, owner, group, kind, field=None):
        entry = {"owner": owner, "group": group, "kind": kind}
        if field:
            entry["field"] = field
        have = table.setdefault(key, [])
        if not any((e["group"], e["kind"]) == (group, kind) for e in have):
            have.append(entry)


def show(repo, path):
    return git(repo, "show", "origin/main:" + path)


def table(repo, path):
    return csv.DictReader(io.StringIO(show(repo, path)))


# "iam Role", "iam Role.spec.policies", "network PrivateEndpoint (note)",
# "authorization.azure.hfl.dev ManagementLock"
CELL = re.compile(r"^([a-z0-9][\w.-]*) ([A-Z]\w*)(?:\.(spec[\w.]*))?(?: \(([^)]*)\))?")


def catalog(m, rows, type_column, official, official_group, repo, ours_group):
    for row in rows:
        t, cls = row[type_column], row["class"]
        if cls == "not-a-resource":
            m.not_resources.add(t)
            continue
        if cls in ("neither", "generic") or ":" in t:
            continue
        for part in row["kind"].split("; "):
            ours = cls in ("ours", "ours-cc", "new") or part.startswith("ours ")
            part = part.removeprefix("ours ")
            found = CELL.match(part)
            if not found:
                # "ours RolePolicyAttachment" names no service: the row's own.
                if ours and re.match(r"^[A-Z]\w*$", part):
                    service = row["kind"].split(" ")[0]
                    m.add(m.types, t, repo, ours_group.format(service), part)
                continue
            service, kind, field, note = found.groups()
            if note == "Cloud Control":
                group = f"{service}.cloudcontrol.aws.hfl.dev"
            elif "." in service:
                group = service
            else:
                group = (ours_group if ours else official_group).format(service)
            # "spec (public access block)" is spec.publicAccessBlock.
            if note and field in (None, "spec") and re.match(r"^[a-z][a-zA-Z0-9]*( [a-z0-9]+)*$", note):
                words = note.split()
                field = "spec." + words[0] + "".join(w.capitalize() for w in words[1:])
            m.add(m.types, t, repo if ours else official, group, kind, field)


def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def singular(s):
    s = norm(s)
    if s.endswith("ies"):
        return s[:-3] + "y"
    if s.endswith(("sses", "xes")):
        return s[:-2]
    return s[:-1] if s.endswith("s") and not s.endswith("ss") else s


def crds(texts):
    """(group, kind, tf2crd) of each CRD."""
    for text in texts:
        group = re.search(r"^  group: (\S+)", text, re.M)
        kind = re.search(r"^    kind: (\S+)", text, re.M)
        if group and kind:
            yield group[1], kind[1], "cnrm.cloud.google.com/tf2crd" in text


def google(m, kcc, cce, google_types):
    for path in sorted((kcc / "config/servicemappings").glob("*.yaml")):
        text = path.read_text()
        group = re.search(r"^  name: (\S+cnrm\.cloud\.google\.com)", text, re.M)[1]
        for name, kind in re.findall(r"^    - name: (google_\w+)\n      kind: (\w+)", text, re.M):
            m.add(m.types, name, "config-connector", group, kind)
    for row in table(cce, "docs/coverage/upjet.csv"):
        if row["terraform"].startswith("google_"):
            service = re.search(r"([a-z0-9]+)\.gcp\.upbound", row["upjet_kind"])
            ours = {(g, k) for g, k, _ in m.cce}
            for group, kind in ours:
                if kind == row["kind"]:
                    m.add(m.types, row["terraform"], "config-connector-extensions", group, kind)
    # A kind named as its Terraform type is: ComputeRegionNetworkFirewallPolicy
    # is google_compute_region_network_firewall_policy.
    named = {}
    for owner, found in (("config-connector", m.kcc), ("config-connector-extensions", m.cce)):
        for group, kind, _ in found:
            named.setdefault(norm(kind), []).append((owner, group, kind))
    for t in google_types:
        for owner, group, kind in named.get(norm(t.removeprefix("google_")), []):
            m.add(m.types, t, owner, group, kind)


def named_azure(m):
    """azurerm_x is the ARM resource named x, the least nested one:
    azurerm_virtual_network is Microsoft.Network/virtualNetworks."""
    by_name = {}
    for arm, kinds in m.arm.items():
        parts = arm.split("/")[1:]
        names = {singular(parts[-1])} | ({singular(parts[-2]) + singular(parts[-1])} if len(parts) > 1 else set())
        for name in names:
            by_name.setdefault(name, []).append((len(parts), arm, kinds))
    return by_name


def azure(m, types):
    by_name = named_azure(m)
    for t in types:
        if t in m.types or t in m.not_resources:
            continue
        found = sorted(by_name.get(singular(t.removeprefix("azurerm_")), []))
        if found:
            for e in found[0][2]:
                m.add(m.types, t, e["owner"], e["group"], e["kind"])


def mapped(m, repo, official, official_domain, ours_domain):
    """The last resort, for a type no record above names: the repository's
    Terraform estimate (resource -> Terraform types) joined with its coverage
    (resource -> kinds). Where a type is listed under several resources, only
    the one named as the type is counts."""
    kinds = {(r["service"], r["resource"]): r for r in table(repo, "docs/coverage/resources.csv")}
    under = {}
    for row in table(repo, "docs/coverage/inputs/terraform/terraform-resources.csv"):
        for t in filter(None, row["terraform_resources"].split(";")):
            under.setdefault(t, []).append((row["service"], row["resource"]))
    known = set(m.types) | m.not_resources
    for t, resources in under.items():
        if t in known:
            continue
        name = singular(t.split("_", 1)[1])
        named = sorted((r for r in resources if name.endswith(singular(r[1].rsplit("/", 1)[-1]))),
                       key=lambda r: (-len(r[1].rsplit("/", 1)[-1]), r[1].count("/")))
        best = named[0] if named else None
        row = kinds.get(best)
        if not row:
            continue
        for column, owner, domain in (("official_kinds", official, official_domain), ("ours_kinds", repo.name, ours_domain)):
            for cell in filter(None, row[column].split(";")):
                group, _, kind = re.sub(r" \(.*\)$", "", cell).rpartition("/")
                service = best[0].split(".googleapis.com")[0].split(".")[-1].lower()
                if "(Cloud Control)" in cell:
                    group = f"{service}.cloudcontrol.aws.hfl.dev"
                m.add(m.types, t, owner, group or f"{service}.{domain}", kind)


def ack_groups(m, ack):
    """A catalog names an ACK service by its API's name (logs), not always by
    the operator's group (cloudwatchlogs). The CRDs the coverage report pins
    say which groups there are."""
    crds = re.findall(r"helm/crds/([a-z0-9]+)\.services\.k8s\.aws_([a-z0-9]+)\.yaml",
                      show(ack, "docs/coverage/sources.yaml"))
    for entries in m.types.values():
        for e in entries:
            service, _, domain = e["group"].partition(".")
            if e["owner"] != "ack" or domain != "services.k8s.aws":
                continue
            k = e["kind"].lower()
            plurals = {k + "s", k + "es", re.sub("y$", "ies", k), k}
            have = {s for s, plural in crds if plural in plurals}
            near = [s for s in have if service in s or s in service]
            if service not in have and len(near) == 1:
                e["group"] = f"{near[0]}.{domain}"


def vendor(m, repo_dir):
    owner = repo_dir.name
    try:
        paths = [p for p in git(repo_dir, "ls-tree", "-r", "--name-only", "origin/main").split()
                 if p.endswith("zz_generated.report.md")]
    except subprocess.CalledProcessError:
        return
    for path in paths:
        header = None
        for line in show(repo_dir, path).splitlines():
            if not line.startswith("|"):
                header = None
                continue
            cells = [c.strip() for c in line.strip("|").split("|")]
            if header is None:
                header = cells
                continue
            if not {"Kind", "API group", "Terraform"} <= set(header) or len(cells) < len(header):
                continue
            row = dict(zip(header, cells))
            for t in re.findall(r"`([a-z0-9]+_\w+)`", row["Terraform"]):
                m.add(m.types, t, owner, row["API group"].strip("`"), row["Kind"].strip("`"))
    if paths:
        m.pins[owner] = git(repo_dir, "rev-parse", "origin/main").strip()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repos", required=True, type=Path)
    ap.add_argument("--kcc", required=True, type=Path)
    args = ap.parse_args()
    ack, aso, cce = (args.repos / r for r in ("ack-extensions", "aso-extensions", "config-connector-extensions"))
    m = Map()
    for repo in (ack, aso, cce):
        m.pins[repo.name] = git(repo, "rev-parse", "origin/main").strip()
    m.pins["k8s-config-connector"] = git(args.kcc, "rev-parse", "HEAD").strip()

    catalog(m, table(ack, "docs/catalog-aws-types.csv"), "terraform_type",
            "ack", "{}.services.k8s.aws", "ack-extensions", "{}.aws.hfl.dev")
    for row in table(ack, "cloudcontrol/zz_generated.upjet.csv"):
        if row["check"] == "entry" and row["subject"].startswith("aws_"):
            kind, group = row["kind"].split(".", 1)
            m.add(m.types, row["subject"], "ack-extensions", group, kind)

    catalog(m, table(aso, "docs/coverage/catalog-azure.csv"), "resource_type",
            "aso", "{}.azure.com", "aso-extensions", "{}.azure.hfl.dev")
    for row in table(aso, "docs/coverage/upjet-checks.csv"):
        # Only where our kind's ID agrees with Upjet's for that type: other
        # rows compare a kind with the nearest resource, not its own.
        if (row["check"], row["result"]) == ("id", "agrees") and row["terraform"].startswith("azurerm_"):
            group, kind = row["kind"].split("/", 1)
            m.add(m.types, row["terraform"], "aso-extensions", group, kind)
    for row in table(aso, "docs/coverage/resources.csv"):
        for column, owner, dom in (("official_kinds", "aso", "azure.com"), ("ours_kinds", "aso-extensions", "azure.hfl.dev")):
            for cell in filter(None, row[column].split(";")):
                group, _, kind = re.sub(r" \(.*\)$", "", cell).rpartition("/")
                m.add(m.arm, row["resource"].lower(), owner, group or f"{row['service'].split('.')[-1].lower()}.{dom}", kind)

    m.kcc = list(crds(p.read_text() for p in sorted((args.kcc / "config/crds/resources").glob("*.yaml"))))
    m.cce = list(crds(show(cce, p) for p in git(cce, "ls-tree", "-r", "--name-only", "origin/main", "config/crds").split()))
    google_types = set()
    for row in table(cce, "docs/coverage/inputs/terraform/terraform-resources.csv"):
        google_types.update(t for t in row.get("terraform_resources", "").split(";") if t.startswith("google_"))
    google_types.update(row["terraform"] for row in table(cce, "docs/coverage/upjet.csv") if row["terraform"].startswith("google_"))
    google(m, args.kcc, cce, google_types)

    azure(m, {t for row in table(aso, "docs/coverage/inputs/terraform/terraform-resources.csv")
              for t in row["terraform_resources"].split(";") if t.startswith("azurerm_")})
    mapped(m, ack, "ack", "services.k8s.aws", "aws.hfl.dev")
    mapped(m, aso, "aso", "azure.com", "azure.hfl.dev")
    mapped(m, cce, "config-connector", "cnrm.cloud.google.com", "gcp.hfl.dev")

    ack_groups(m, ack)

    for repo_dir in sorted(args.repos.glob("*-krm-extensions")):
        vendor(m, repo_dir)

    out = {
        "about": "Generated by terraform_kinds.py; do not edit.",
        "pins": dict(sorted(m.pins.items())),
        "types": dict(sorted(m.types.items())),
        "armTypes": dict(sorted(m.arm.items())),
        "notResources": sorted(m.not_resources),
    }
    OUT.write_text(json.dumps(out, indent=1) + "\n")
    by = {}
    for t in out["types"]:
        by[t.split("_")[0]] = by.get(t.split("_")[0], 0) + 1
    print(f"{len(out['types'])} Terraform types, {len(out['armTypes'])} ARM types; " +
          ", ".join(f"{k} {v}" for k, v in sorted(by.items())), file=sys.stderr)


if __name__ == "__main__":
    main()
