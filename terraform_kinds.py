#!/usr/bin/env python3
"""Write terraform-kinds.json: for each Terraform resource type, the KRM kinds
that exist for it. It is the one file consumers of that fact read (gen.py,
gtfo).

  python3 terraform_kinds.py --repos <folder holding the repositories> \
    --kcc <k8s-config-connector checkout> --crds <upstream operators' CRDs>

hack/fetch-upstream-crds.sh fetches what --kcc and --crds name.

Inputs, most authoritative first. A kind two inputs name keeps the first's.
  1. the extension repositories' ledgers, where each records the Terraform
     resource a kind is (and where the two do not line up: a type that is a
     field of a kind);
  2. Config Connector's servicemappings, the vendor repositories' reports, and
     terraform-map.yaml, the one file written by hand (operators we do not
     generate);
  3. rows inferred by name or from a coverage estimate, only for a type
     nothing above covers, and marked "inferred".

Every kind named must be in a CRD: of our repository, or of the upstream
operator. One that is not is listed under "unverified" and left out of "types";
fix it in the repository it comes from. terraform-map.yaml's rows name kinds of
operators whose CRDs are not read here, and are marked "hand".

"stated" lists the rows more than one input holds: each should end up in one.

Our repositories are read at their origin/main; the file records the commits.
"""

import argparse
import csv
import io
import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
LEDGER, RECORD, HAND, INFERRED = range(4)
csv.field_size_limit(sys.maxsize)


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def show(repo, path):
    return git(repo, "show", "origin/main:" + path)


def files(repo):
    return sorted(git(repo, "ls-tree", "-r", "--name-only", "origin/main").split())


def table(repo, path):
    return list(csv.DictReader(io.StringIO(show(repo, path))))


def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def singular(s):
    s = norm(s)
    if s.endswith("ies"):
        return s[:-3] + "y"
    if s.endswith(("sses", "xes")):
        return s[:-2]
    return s[:-1] if s.endswith("s") and not s.endswith("ss") else s


def crds(text):
    """(group, kind) of each CRD of a file, which may hold several."""
    for doc in re.split(r"(?m)^---\s*$", text):
        if "kind: CustomResourceDefinition" not in doc:
            continue
        group = re.search(r"(?m)^  group: (\S+)", doc)
        kind = re.search(r"(?m)^    kind: (\S+)", doc)
        if group and kind:
            yield group[1], kind[1]


def annotated(text):
    """(group, kind, types) of each CRD that names the Terraform types it
    stands in for (hfl.dev/terraform), which gen.py puts on its kind page."""
    for doc in re.split(r"(?m)^---\s*$", text):
        types = re.search(r"(?m)^    hfl\.dev/terraform: (.+)$", doc)
        if types:
            for group, kind in crds(doc):
                yield group, kind, re.findall(r"[a-z0-9]+_\w+", types[1])


# The ACK controller a catalog means where it names a service by its AWS API.
ACK_SERVICE = {"aps": "prometheusservice", "bedrockagentcore": "bedrockagentcorecontrol", "cassandra": "keyspaces",
               "certificatemanager": "acm", "elasticloadbalancingv2": "elbv2", "events": "eventbridge",
               "logs": "cloudwatchlogs", "msk": "kafka", "rbin": "recyclebin", "stepfunctions": "sfn"}

# Words a catalog puts after a kind that are not a field of it.
NOTES = {"adopted"}


class Map:
    def __init__(self):
        # key -> (group, kind) -> (rank, field, source, owner, extra)
        self.types, self.arm = {}, {}
        # (key, group, kind) -> the inputs that state it
        self.stated = {}
        self.not_resources = set()

    def add(self, into, key, rank, source, owner, group, kind, field="", **extra):
        # A CRD's annotation is the kind itself, generated with its repository's
        # report: not a second place the row is kept.
        if rank != INFERRED and "/crds/" not in source:
            self.stated.setdefault((key, group, kind), set()).add(source)
        have = into.setdefault(key, {})
        # Hand rows name no group, so two operators' Cluster are two rows.
        slot = (group, kind, owner if rank == HAND else "")
        row = (rank, field, source, owner, extra)
        old = have.get(slot)
        if old is None or row[:4] < old[:4]:
            have[slot] = row

    def covered(self, t):
        return t in self.types or t in self.not_resources


# "iam Role", "iam Role.spec.policies", "s3 Bucket.spec (public access block)",
# "authorization.azure.hfl.dev ManagementLock"
CELL = re.compile(r"^([a-z0-9][\w.-]*) ([A-Z]\w*)(?:\.(spec[\w.]*))?(?: \(([^)]*)\))?")


def catalog(m, rows, source, type_column, official, official_group, repo, ours_group):
    """A catalog of Terraform types: one row each, saying which kind holds it."""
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
                    m.add(m.types, t, LEDGER, source, repo, ours_group.format(row["kind"].split(" ")[0]), part)
                continue
            service, kind, field, note = found.groups()
            if note == "Cloud Control":
                group = f"{service}.cloudcontrol.aws.hfl.dev"
            elif "." in service:
                group = service
            else:
                group = (ours_group if ours else official_group).format(service)
            # "spec (public access block)" is spec.publicAccessBlock.
            if note in NOTES:
                m.add(m.types, t, LEDGER, source, repo if ours else official, group, kind, field or "", note=note)
                continue
            if note and field in (None, "spec") and re.match(r"^[a-z][a-zA-Z0-9]*( [a-z0-9]+)*$", note):
                words = note.split()
                field = "spec." + words[0] + "".join(w.capitalize() for w in words[1:])
            m.add(m.types, t, LEDGER, source, repo if ours else official, group, kind, field or "")


def ledgers(m, ack, aso, cce, ours, kcc_kinds):
    """What the extension repositories record about Terraform."""
    a = "ack-extensions/"
    catalog(m, table(ack, "docs/catalog-aws-types.csv"), a + "docs/catalog-aws-types.csv", "terraform_type",
            "ack", "{}.services.k8s.aws", "ack-extensions", "{}.aws.hfl.dev")
    for row in table(ack, "cloudcontrol/zz_generated.upjet.csv"):
        if row["check"] == "entry" and row["subject"].startswith("aws_"):
            kind, group = row["kind"].split(".", 1)
            m.add(m.types, row["subject"], LEDGER, a + "cloudcontrol/zz_generated.upjet.csv", "ack-extensions", group, kind)

    b = "aso-extensions/"
    catalog(m, table(aso, "docs/coverage/catalog-azure.csv"), b + "docs/coverage/catalog-azure.csv", "resource_type",
            "aso", "{}.azure.com", "aso-extensions", "{}.azure.hfl.dev")
    for row in table(aso, "docs/coverage/upjet-ledger.csv"):
        t = row["upjet_terraform"]
        # Where the two resources' IDs differ, Upjet's is only the nearest one.
        if t.startswith("azurerm_") and "/" in row["kind"] and row["upjet_id_check"] != "differs":
            group, kind = row["kind"].split("/", 1)
            m.add(m.types, t, LEDGER, b + "docs/coverage/upjet-ledger.csv", "aso-extensions", group, kind)

    c = "config-connector-extensions/"
    ledger = json.loads(show(cce, "hack/upjet/provider-upjet-gcp.json"))
    # The ledger names a Config Connector kind alone; its group is the CRD's.
    groups = {}
    for group, kind in sorted(kcc_kinds):
        groups.setdefault(kind, group)
    for entry in ledger["entries"]:
        t = entry["facts"].get("terraform", "")
        for kind in entry["ours"].get("officialKinds") or []:
            if t.startswith("google_"):
                m.add(m.types, t, LEDGER, c + "hack/upjet/provider-upjet-gcp.json", "config-connector",
                      groups.get(kind, "cnrm.cloud.google.com"), kind)
    for row in table(cce, "docs/coverage/upjet.csv"):
        if row["terraform"].startswith("google_"):
            for group, kind in sorted(ours["config-connector-extensions"]):
                if kind == row["kind"]:
                    m.add(m.types, row["terraform"], LEDGER, c + "docs/coverage/upjet.csv",
                          "config-connector-extensions", group, kind)


def servicemappings(m, kcc):
    for path in sorted((kcc / "config/servicemappings").glob("*.yaml")):
        text = path.read_text()
        group = re.search(r"(?m)^  name: (\S+cnrm\.cloud\.google\.com)", text)
        for name, kind in re.findall(r"(?m)^    - name: (google_\w+)\n      kind: (\w+)", text):
            m.add(m.types, name, RECORD, "k8s-config-connector/config/servicemappings", "config-connector", group[1], kind)


def vendor(m, repo_dir):
    owner = repo_dir.name
    paths = [p for p in files(repo_dir) if p.endswith("zz_generated.report.md")]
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
                m.add(m.types, t, RECORD, f"{owner}/{path}", owner, row["API group"].strip("`"), row["Kind"].strip("`"))


def hand(m, path):
    """terraform-map.yaml: operator -> Kind or group/Kind -> types."""
    for owner, kinds in sorted((yaml.safe_load(path.read_text()) or {}).items()):
        for name, types in sorted(kinds.items()):
            group, _, kind = name.rpartition("/")
            for order, t in enumerate(types):
                m.add(m.types, t, HAND, "terraform-map.yaml", owner, group, kind, hand=True, name=name, order=order)


def arm_types(m, aso):
    for row in table(aso, "docs/coverage/resources.csv"):
        for column, owner, domain in (("official_kinds", "aso", "azure.com"), ("ours_kinds", "aso-extensions", "azure.hfl.dev")):
            for cell in filter(None, row[column].split(";")):
                group, _, kind = re.sub(r" \(.*\)$", "", cell).rpartition("/")
                m.add(m.arm, row["resource"].lower(), RECORD, "aso-extensions/docs/coverage/resources.csv", owner,
                      group or f"{row['service'].split('.')[-1].lower()}.{domain}", kind)


def infer(m, ack, aso, cce, kcc_kinds, ours):
    """Rows no input states, for types nothing above covers."""
    under = {}
    for repo in (ack, aso, cce):
        under[repo] = found = {}
        for row in table(repo, "docs/coverage/inputs/terraform/terraform-resources.csv"):
            for t in filter(None, row["terraform_resources"].split(";")):
                found.setdefault(t, []).append((row["service"], row["resource"]))
    uncovered = {repo: sorted(t for t in found if not m.covered(t)) for repo, found in under.items()}

    # azurerm_x is the ARM resource named x, the least nested one.
    by_name = {}
    for arm, rows in m.arm.items():
        parts = arm.split("/")[1:]
        names = {singular(parts[-1])} | ({singular(parts[-2]) + singular(parts[-1])} if len(parts) > 1 else set())
        for name in names:
            by_name.setdefault(name, []).append((len(parts), arm, rows))
    for t in uncovered[aso]:
        found = sorted(by_name.get(singular(t.removeprefix("azurerm_")), []), key=lambda f: f[:2])
        if t.startswith("azurerm_") and found:
            for (group, kind, _), row in sorted(found[0][2].items()):
                m.add(m.types, t, INFERRED, "name of the ARM type", row[3], group, kind, inferred=True)

    # A kind named as its Google type is.
    named = {}
    for owner, kinds in (("config-connector", kcc_kinds), ("config-connector-extensions", ours["config-connector-extensions"])):
        for group, kind in sorted(kinds):
            named.setdefault(norm(kind), []).append((owner, group, kind))
    for t in uncovered[cce]:
        for owner, group, kind in named.get(norm(t.removeprefix("google_")), []):
            if t.startswith("google_"):
                m.add(m.types, t, INFERRED, "name of the kind", owner, group, kind, inferred=True)

    # The coverage estimate's resource whose name the type ends in.
    for repo, official, official_domain, ours_domain in (
            (ack, "ack", "services.k8s.aws", "aws.hfl.dev"), (aso, "aso", "azure.com", "azure.hfl.dev"),
            (cce, "config-connector", "cnrm.cloud.google.com", "gcp.hfl.dev")):
        kinds = {(r["service"], r["resource"]): r for r in table(repo, "docs/coverage/resources.csv")}
        source = repo.name + "/docs/coverage/inputs/terraform/terraform-resources.csv"
        for t in uncovered[repo]:
            if m.covered(t):
                continue
            name = singular(t.split("_", 1)[1])
            matches = sorted((r for r in under[repo][t] if name.endswith(singular(r[1].rsplit("/", 1)[-1]))),
                             key=lambda r: (-len(r[1].rsplit("/", 1)[-1]), r[1].count("/"), r))
            row = kinds.get(matches[0]) if matches else None
            if not row:
                continue
            service = matches[0][0].split(".googleapis.com")[0].split(".")[-1].lower()
            for column, owner, domain in (("official_kinds", official, official_domain), ("ours_kinds", repo.name, ours_domain)):
                for cell in filter(None, row[column].split(";")):
                    group, _, kind = re.sub(r" \(.*\)$", "", cell).rpartition("/")
                    if "(Cloud Control)" in cell:
                        group = f"{service}.cloudcontrol.aws.hfl.dev"
                    m.add(m.types, t, INFERRED, source, owner, group or f"{service}.{domain}", kind, inferred=True)


def verify(into, known):
    """Leaves out the rows whose kind no CRD defines. An ACK row whose group is
    wrong (a catalog names a service by its API, msk for kafka) takes the one
    group that does define the kind, where there is exactly one."""
    unverified = []
    for key in sorted(into):
        rows = into[key]
        for slot in sorted(rows):
            group, kind, _ = slot
            row = rows[slot]
            if row[4].get("hand") or (group, kind) in known:
                continue
            del rows[slot]
            if row[3] == "ack":
                service = group.split(".")[0]
                alias = f"{ACK_SERVICE.get(service, service)}.services.k8s.aws"
                if (alias, kind) in known:
                    rows.setdefault((alias, kind, ""), row)
                    continue
                near = sorted(g for g, k in known if k == kind and g.endswith(".services.k8s.aws"))
                if len(near) == 1:
                    rows.setdefault((near[0], kind, ""), row)
                    continue
            unverified.append({"type": key, "owner": row[3], "group": group, "kind": kind, "source": row[2]})
        if not rows:
            del into[key]
    return unverified


def entries(rows):
    out = []
    for (group, kind, _), (rank, field, source, owner, extra) in sorted(rows.items(), key=lambda r: (r[1][0], r[1][3], r[0])):
        e = {"owner": owner, "group": group, "kind": kind, "source": source}
        if field:
            e["field"] = field
        e.update(sorted(extra.items()))
        out.append(e)
    return out


def hand_map(out):
    """terraform-map.yaml as published: operator -> Kind or group/Kind -> types,
    in the order written. What gen.py puts on the operators' kind pages."""
    found = {}
    for t, rows in out["types"].items():
        for e in rows:
            if e.get("hand"):
                found.setdefault(e["owner"], {}).setdefault(e["name"], []).append((e["order"], t))
    return {owner: {name: [t for _, t in sorted(types)] for name, types in names.items()} for owner, names in found.items()}


def stale(published, path):
    """The operators whose rows in terraform-map.yaml are not the published
    ones: the file was edited and the JSON not regenerated."""
    with open(path) as f:
        written = yaml.safe_load(f) or {}
    want = {owner: {name: list(dict.fromkeys(types)) for name, types in names.items() if types}
            for owner, names in written.items() if names}
    return sorted(o for o in set(want) | set(published) if want.get(o) != published.get(o))


def generate(repos, kcc, upstream, handmap):
    ack, aso, cce = (repos / r for r in ("ack-extensions", "aso-extensions", "config-connector-extensions"))
    pins = {repo.name: git(repo, "rev-parse", "origin/main").strip() for repo in (ack, aso, cce)}
    pins["k8s-config-connector"] = git(kcc, "rev-parse", "HEAD").strip()
    vendors = sorted(repos.glob("*-krm-extensions"))

    ours, marked = {}, []
    for repo in (ack, aso, cce, *vendors):
        ours[repo.name] = set()
        for p in files(repo):
            if "/crds/" in "/" + p and p.endswith((".yaml", ".yml")):
                text = show(repo, p)
                ours[repo.name] |= set(crds(text))
                marked += [(repo.name, p, *a) for a in annotated(text)]
    kcc_kinds = {c for p in sorted((kcc / "config/crds/resources").glob("*.yaml")) for c in crds(p.read_text())}
    known = set(kcc_kinds).union(*ours.values())
    for root in upstream:
        for p in sorted(root.rglob("*.y*ml")):
            known |= set(crds(p.read_text()))

    m = Map()
    arm_types(m, aso)
    ledgers(m, ack, aso, cce, ours, kcc_kinds)
    servicemappings(m, kcc)
    for repo in vendors:
        pins[repo.name] = git(repo, "rev-parse", "origin/main").strip()
        vendor(m, repo)
    for owner, p, group, kind, types in marked:
        for t in types:
            m.add(m.types, t, RECORD, f"{owner}/{p}", owner, group, kind)
    hand(m, handmap)
    # Verified before inference, so a type whose only row is wrong is inferred
    # like any other uncovered one.
    unverified = verify(m.types, known) + verify(m.arm, known)
    infer(m, ack, aso, cce, kcc_kinds, ours)
    unverified += verify(m.types, known)
    return {
        "about": "Generated by terraform_kinds.py; do not edit.",
        "pins": dict(sorted(pins.items())),
        "types": {t: entries(rows) for t, rows in sorted(m.types.items())},
        "armTypes": {t: entries(rows) for t, rows in sorted(m.arm.items())},
        "notResources": sorted(m.not_resources),
        "unverified": unverified,
        "stated": [{"type": k[0], "group": k[1], "kind": k[2], "sources": sorted(v)}
                   for k, v in sorted(m.stated.items()) if len(v) > 1],
    }


def lost(old, new):
    """Why a new file must not replace the one there: an input it was built
    from is gone, or many of its rows are."""
    why = [f"{name} was an input and is not now" for name in sorted(set(old["pins"]) - set(new["pins"]))]
    for table in ("types", "armTypes"):
        gone = sorted(set(old[table]) - set(new[table]))
        if len(gone) > max(5, len(old[table]) // 100):
            why.append(f"{len(gone)} of {len(old[table])} {table} are gone, {', '.join(gone[:5])} among them")
    return why


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repos", required=True, type=Path)
    ap.add_argument("--kcc", required=True, type=Path)
    ap.add_argument("--crds", action="append", type=Path, required=True, help="a directory of upstream operators' CRDs; repeatable")
    ap.add_argument("--hand", type=Path, default=HERE / "terraform-map.yaml")
    ap.add_argument("--out", type=Path, default=HERE / "terraform-kinds.json")
    ap.add_argument("--allow-loss", action="store_true", help="write even though inputs or many types are gone")
    args = ap.parse_args(argv)
    out = generate(args.repos, args.kcc, args.crds, args.hand)
    if args.out.exists() and not args.allow_loss:
        why = lost(json.loads(args.out.read_text()), out)
        if why:
            sys.exit(f"{args.out.name} not written:\n  " + "\n  ".join(why) + "\n(--allow-loss writes it anyway)")
    args.out.write_text(json.dumps(out, indent=1) + "\n")
    print(f"{len(out['types'])} Terraform types, {len(out['armTypes'])} ARM types, "
          f"{len(out['unverified'])} rows without a CRD, {len(out['stated'])} stated twice", file=sys.stderr)


if __name__ == "__main__":
    main()
