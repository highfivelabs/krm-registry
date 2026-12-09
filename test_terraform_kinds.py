"""terraform_kinds.py on small repositories, and the committed file.
python3 -m unittest test_terraform_kinds"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

import terraform_kinds as tk

HERE = Path(__file__).resolve().parent


def crd(group, kind):
    return (f"apiVersion: apiextensions.k8s.io/v1\nkind: CustomResourceDefinition\nspec:\n"
            f"  group: {group}\n  names:\n    kind: {kind}\n    plural: {kind.lower()}s\n")


def csv(header, *rows):
    return "\n".join([header, *rows]) + "\n"


def repository(root, name, tree):
    d = root / name
    for path, text in tree.items():
        (d / path).parent.mkdir(parents=True, exist_ok=True)
        (d / path).write_text(text)
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@example.com", GIT_AUTHOR_DATE="2026-01-01T00:00:00Z", GIT_COMMITTER_DATE="2026-01-01T00:00:00Z")
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "fixture"], ["update-ref", "refs/remotes/origin/main", "HEAD"]):
        subprocess.run(["git", "-C", str(d), "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
                       check=True, env=env, capture_output=True)
    return d


ESTIMATE = "docs/coverage/inputs/terraform/terraform-resources.csv"
RESOURCES = "docs/coverage/resources.csv"
EST_HEAD = "service,resource,terraform_resources"
RES_HEAD = "service,resource,official_kinds,ours_kinds"


def world(root, order=1):
    """order -1 writes every CSV's rows backwards."""
    def table(header, *rows):
        return csv(header, *rows[::order])

    repository(root, "ack-extensions", {
        "docs/catalog-aws-types.csv": table(
            "terraform_type,modules,class,kind,note",
            "aws_iam_role,1,ack,iam Role,",
            # one to many: a block that is also a kind of its own
            "aws_iam_role_policy_attachment,1,ack-field,iam Role.spec.policies; ours RolePolicyAttachment,",
            # many to one: two types are fields of one kind
            "aws_s3_bucket_versioning,1,ack-field,s3 Bucket.spec (versioning),",
            "aws_s3_bucket_public_access_block,1,ack-field,s3 Bucket.spec (public access block),",
            # the catalog's service name is not the operator's group
            "aws_msk_configuration,1,ack,msk Configuration,",
            "aws_typo,1,ack,iam Nonesuch,",
            # a service the catalog names by its API, and a kind two controllers have
            "aws_msk_cluster,1,ack,msk Cluster,",
            "aws_default_vpc,1,ack,s3 Bucket (adopted),",
            "aws_acm_certificate_validation,1,not-a-resource,,"),
        "cloudcontrol/zz_generated.upjet.csv": table(
            "type,kind,check,subject", "AWS::IAM::Role,Role.iam.cloudcontrol.aws.hfl.dev,entry,aws_iam_role",
            "AWS::IAM::RolePolicy,RolePolicyAttachment.iam.aws.hfl.dev,entry,aws_iam_role_policy_attachment"),
        "config/crds/a.yaml": crd("iam.aws.hfl.dev", "RolePolicyAttachment"),
        "cloudcontrol/config/crds/b.yaml": crd("iam.cloudcontrol.aws.hfl.dev", "Role"),
        RESOURCES: table(RES_HEAD, "iam,Role,Role,"),
        ESTIMATE: table(EST_HEAD, "iam,Role,aws_iam_role"),
    })
    repository(root, "aso-extensions", {
        "docs/coverage/catalog-azure.csv": table("resource_type,modules,class,kind", "azurerm_role_assignment,1,aso,authorization RoleAssignment"),
        "docs/coverage/upjet-ledger.csv": table("kind,arm_type,upjet_terraform,upjet_id_check", "x.azure.hfl.dev/Lock,Microsoft.Authorization/locks,azurerm_management_lock,agrees",
                                                "x.azure.hfl.dev/Lock,Microsoft.Authorization/locks,azurerm_nearest_only,differs"),
        "docs/coverage/upjet-checks.csv": table("check,kind,terraform,result"),
        "config/crds/a.yaml": crd("x.azure.hfl.dev", "Lock"),
        RESOURCES: table(RES_HEAD, "Microsoft.Network,Microsoft.Network/virtualNetworks,network.azure.com/VirtualNetwork,",
                         "Microsoft.Network,Microsoft.Network/virtualNetworks/subnets,network.azure.com/VirtualNetworksSubnet,"),
        ESTIMATE: table(EST_HEAD, "Microsoft.Network,Microsoft.Network/virtualNetworks,azurerm_virtual_network;azurerm_subnet"),
    })
    repository(root, "config-connector-extensions", {
        "hack/upjet/provider-upjet-gcp.json": json.dumps({"entries": [
            {"facts": {"terraform": "google_folder"}, "ours": {"officialKinds": ["Folder"]}}]}),
        "docs/coverage/upjet.csv": table("kind,terraform", "ComputeThing,google_compute_thing"),
        "config/crds/a.yaml": crd("compute.gcp.hfl.dev", "ComputeThing"),
        RESOURCES: table(RES_HEAD, "compute.googleapis.com,compute.googleapis.com/Thing,,ComputeThing"),
        ESTIMATE: table(EST_HEAD, "compute.googleapis.com,compute.googleapis.com/Thing,google_compute_thing"),
    })
    repository(root, "github-krm-extensions", {
        "zz_generated.report.md": "| Kind | API group | Terraform |\n| --- | --- | --- |\n"
                                  "| Repository | `repository.github.hfl.dev` | `github_repository` |\n",
        "config/crds/a.yaml": crd("repository.github.hfl.dev", "Repository"),
        "config/crds/b.yaml": crd("actions.github.hfl.dev", "Secret").replace("spec:\n", "metadata:\n  annotations:\n    hfl.dev/terraform: github_secret\nspec:\n"),
    })
    kcc = repository(root, "kcc", {
        "config/servicemappings/rm.yaml": "spec:\n  resources: []\nmetadata:\n  name: resourcemanager.cnrm.cloud.google.com\n",
        "config/crds/resources/folder.yaml": crd("resourcemanager.cnrm.cloud.google.com", "Folder"),
    })
    upstream = root / "upstream"
    upstream.mkdir()
    (upstream / "ack.yaml").write_text("\n---\n".join(crd(f"{s}.services.k8s.aws", k) for s, k in
                                                     (("iam", "Role"), ("s3", "Bucket"), ("kafka", "Configuration"), ("kafka", "Cluster"), ("eks", "Cluster"))))
    (upstream / "aso.yaml").write_text("\n---\n".join(crd(g, k) for g, k in
                                                     (("network.azure.com", "VirtualNetwork"), ("network.azure.com", "VirtualNetworksSubnet"),
                                                      ("authorization.azure.com", "RoleAssignment"))))
    hand = root / "terraform-map.yaml"
    hand.write_text("some-operator:\n  Tunnel:\n  - cloudflare_tunnel\n  - cloudflare_record\n")
    return tk.generate(root, kcc, [upstream], hand)


def kinds(out, t):
    return [(e["owner"], e["group"], e["kind"], e.get("field", "")) for e in out["types"].get(t, [])]


class Golden(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = world(Path(tempfile.mkdtemp()))

    def test_one_to_one(self):
        self.assertEqual(kinds(self.out, "aws_msk_configuration"), [("ack", "kafka.services.k8s.aws", "Configuration", "")])
        self.assertEqual(kinds(self.out, "google_folder"), [("config-connector", "resourcemanager.cnrm.cloud.google.com", "Folder", "")])
        self.assertEqual(kinds(self.out, "github_repository"), [("github-krm-extensions", "repository.github.hfl.dev", "Repository", "")])

    def test_one_to_many(self):
        self.assertEqual(kinds(self.out, "aws_iam_role_policy_attachment"), [
            ("ack", "iam.services.k8s.aws", "Role", "spec.policies"),
            ("ack-extensions", "iam.aws.hfl.dev", "RolePolicyAttachment", "")])
        self.assertEqual(kinds(self.out, "aws_iam_role"), [
            ("ack", "iam.services.k8s.aws", "Role", ""),
            ("ack-extensions", "iam.cloudcontrol.aws.hfl.dev", "Role", "")])
        self.assertEqual([e["kind"] for e in self.out["types"]["cloudflare_tunnel"]], ["Tunnel"])

    def test_many_to_one(self):
        for t, field in (("aws_s3_bucket_versioning", "spec.versioning"), ("aws_s3_bucket_public_access_block", "spec.publicAccessBlock")):
            self.assertEqual(kinds(self.out, t), [("ack", "s3.services.k8s.aws", "Bucket", field)])

    def test_a_catalog_service_named_by_its_api(self):
        self.assertEqual(kinds(self.out, "aws_msk_cluster"), [("ack", "kafka.services.k8s.aws", "Cluster", "")])

    def test_a_note_that_is_no_field(self):
        self.assertEqual(kinds(self.out, "aws_default_vpc"), [("ack", "s3.services.k8s.aws", "Bucket", "")])
        self.assertEqual(self.out["types"]["aws_default_vpc"][0]["note"], "adopted")

    def test_a_crd_annotation_is_a_row(self):
        self.assertEqual(kinds(self.out, "github_secret"), [("github-krm-extensions", "actions.github.hfl.dev", "Secret", "")])

    def test_a_lost_input_or_many_lost_types_are_not_written(self):
        old = {"pins": {"a": "1", "gone": "2"}, "types": {f"t{i}": [] for i in range(100)}, "armTypes": {}}
        why = tk.lost(old, {"pins": {"a": "1"}, "types": {}, "armTypes": {}})
        self.assertEqual(len(why), 2, why)
        self.assertEqual(tk.lost(old, old), [])

    def test_arm_types(self):
        self.assertEqual([e["kind"] for e in self.out["armTypes"]["microsoft.network/virtualnetworks/subnets"]], ["VirtualNetworksSubnet"])
        self.assertEqual(kinds(self.out, "azurerm_subnet"), [("aso", "network.azure.com", "VirtualNetworksSubnet", "")])
        self.assertTrue(self.out["types"]["azurerm_virtual_network"][0]["inferred"])

    def test_only_what_the_ledgers_agree_on(self):
        self.assertEqual(kinds(self.out, "azurerm_management_lock"), [("aso-extensions", "x.azure.hfl.dev", "Lock", "")])
        self.assertNotIn("azurerm_nearest_only", self.out["types"])
        self.assertEqual(self.out["notResources"], ["aws_acm_certificate_validation"])

    def test_a_kind_no_crd_defines_is_not_published(self):
        self.assertNotIn("aws_typo", self.out["types"])
        self.assertEqual([(u["type"], u["kind"]) for u in self.out["unverified"]], [("aws_typo", "Nonesuch")])

    def test_what_two_inputs_state_is_listed(self):
        self.assertIn("google_compute_thing", self.out["types"])
        self.assertEqual([s["type"] for s in self.out["stated"]], ["aws_iam_role_policy_attachment"])

    def test_hand_rows_keep_their_order(self):
        self.assertEqual({t: self.out["types"][t][0]["order"] for t in ("cloudflare_tunnel", "cloudflare_record")},
                         {"cloudflare_tunnel": 0, "cloudflare_record": 1})

    def test_the_same_whatever_order_the_rows_come_in(self):
        other = world(Path(tempfile.mkdtemp()), order=-1)
        strip = lambda o: json.dumps({k: v for k, v in o.items() if k != "pins"}, sort_keys=False)
        self.assertEqual(strip(self.out), strip(other))


class Committed(unittest.TestCase):
    """terraform-kinds.json as published."""

    @classmethod
    def setUpClass(cls):
        cls.out = json.loads((HERE / "terraform-kinds.json").read_text())

    def test_known_types(self):
        for t, kind in (("aws_iam_role", "Role"), ("aws_s3_bucket", "Bucket"), ("google_billing_budget", "BillingBudgetsBudget"),
                        ("aws_msk_cluster", "Cluster"), ("aws_acm_certificate", "Certificate"),
                        ("azurerm_virtual_network", "VirtualNetwork"), ("azurerm_subnet", "VirtualNetworksSubnet")):
            self.assertIn(kind, [e["kind"] for e in self.out["types"][t]], t)

    def test_every_row_names_its_input(self):
        for table in ("types", "armTypes"):
            for t, entries in self.out[table].items():
                for e in entries:
                    self.assertTrue(e["source"] and e["kind"] and (e["group"] or e.get("hand")), (t, e))

    def test_gen_gets_what_terraform_map_says(self):
        written = yaml.safe_load((HERE / "terraform-map.yaml").read_text())
        want = {owner: {name: list(dict.fromkeys(types)) for name, types in names.items() if types}
                for owner, names in written.items() if names}
        self.assertEqual(tk.hand_map(self.out), want)
        self.assertEqual(tk.stale(tk.hand_map(self.out), HERE / "terraform-map.yaml"), [])


if __name__ == "__main__":
    unittest.main()
