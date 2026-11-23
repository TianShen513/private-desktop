import json
import unittest

from private_desktop.privacy import (
    MAX_NODES, MAX_STRING_LENGTH, TOKEN_PATTERN, PrivacyError, SnapshotProjector,
    contains_private_placeholder, placeholder, validate_json,
)


def snapshot(tree=None, snapshot_id="s123"):
    return {"ok": True, "command": "snapshot", "data": {
        "app": "Private application", "snapshot_id": snapshot_id, "complete": True,
        "tree": tree if tree is not None else {"role": "window"},
    }}


class PlaceholderTests(unittest.TestCase):
    def test_placeholders_are_fresh_and_keep_no_mapping(self):
        tokens = {placeholder() for _ in range(64)}
        self.assertEqual(len(tokens), 64)
        for token in tokens:
            self.assertRegex(token, TOKEN_PATTERN)
        projector = SnapshotProjector([])
        projector.project(snapshot({"role": "window", "name": "person@example.com"}), "app")
        self.assertNotIn("person@example.com", repr(projector.__dict__))

    def test_equal_values_cannot_be_matched_within_or_across_snapshots(self):
        # A typed guess must not be confirmable by comparing placeholders.
        projector = SnapshotProjector([])
        raw = snapshot({"role": "window", "children": [
            {"role": "statictext", "name": "4321", "value": "4321"},
            {"role": "textfield", "name": "4321", "value": "4321", "ref_id": "@s123:e1"},
        ]})
        first, _ = projector.project(raw, "app")
        second, _ = projector.project(raw, "app")
        tokens = [node[field] for result in (first, second)
                  for node in result["tree"]["children"] for field in ("name", "value")]
        tokens += [first["app"], second["app"]]
        self.assertEqual(len(set(tokens)), len(tokens))

    def test_placeholder_detection(self):
        for value in ("<PRIVATE:abc>", "[PRIVATE_1]", "prefix <email_2>", "{redacted:1}"):
            self.assertTrue(contains_private_placeholder(value))
        self.assertFalse(contains_private_placeholder("A literal public note."))


class ProjectionTests(unittest.TestCase):
    def test_nested_secrets_numeric_values_and_metadata_do_not_escape(self):
        projector = SnapshotProjector(["Save"])
        raw = snapshot({"role": "window", "name": "Secret Account", "children": [
            {"role": "textfield", "name": "person@example.com", "value": 123456789,
             "description": {"nested": "private description"}, "hint": "secret hint",
             "ref_id": "@s123:e1", "native_id": {"value": "API_KEY=secret"},
             "metadata": ["metadata secret"], "bounds": {"x": 445566, "y": 99999}},
            {"role": "button", "name": "Save", "value": "Save", "ref_id": "@s123:e2",
             "available_actions": ["Click", "private action"],
             "states": ["focused", "state secret"]},
        ]})
        raw["data"]["window"] = {"id": "private-window-id", "title": "private title"}
        raw["data"]["extra"] = {"arbitrary": "extra secret"}
        result, refs = projector.project(raw, "Pinned private app")
        encoded = json.dumps(result)
        for value in ("Secret Account", "person@example.com", "123456789", "private description",
                      "secret hint", "API_KEY", "metadata secret", "445566", "private action",
                      "state secret", "private-window-id", "private title", "extra secret",
                      "Pinned private app"):
            self.assertNotIn(value, encoded)
        self.assertEqual(refs, {"@s1:e1": "@s123:e1", "@s1:e2": "@s123:e2"})
        self.assertEqual(result["tree"]["children"][1]["name"], "Save")
        self.assertRegex(result["tree"]["children"][1]["value"], TOKEN_PATTERN)
        self.assertEqual(result["tree"]["children"][1]["states"], {"focused": True})
        self.assertNotIn("native_id", encoded)
        self.assertNotIn("bounds", encoded)

    def test_unknown_roles_are_hidden_and_boolean_states_are_vetted(self):
        projector = SnapshotProjector([])
        projected, _ = projector.project(snapshot({"role": "a private custom role",
            "states": {"focused": True, "disabled": False, "private-state": True}}), "app")
        self.assertRegex(projected["tree"]["role"], TOKEN_PATTERN)
        self.assertEqual(projected["tree"]["states"], {"focused": True, "disabled": False})

    def test_label_allowlist_is_exact_and_values_always_hidden(self):
        projector = SnapshotProjector(["Save"])
        result, _ = projector.project(snapshot({"role": "button", "name": " Save", "title": "Save",
            "label": "save", "value": True}), "Save")
        self.assertEqual(result["tree"]["title"], "Save")
        for field in ("name", "label", "value"):
            self.assertRegex(result["tree"][field], TOKEN_PATTERN)
        self.assertRegex(result["app"], TOKEN_PATTERN)

    def test_backend_snapshot_ids_and_ref_numbers_are_not_forwarded(self):
        projector = SnapshotProjector([])
        raw = snapshot({"role": "window", "children": [
            {"role": "button", "ref_id": "@sLEAKED0SECRET0BYTES:e90210"},
            {"role": "button"},
            {"role": "button", "ref_id": "@sLEAKED0SECRET0BYTES:e7"},
        ]}, snapshot_id="sLEAKED0SECRET0BYTES")
        result, refs = projector.project(raw, "app")
        encoded = json.dumps(result)
        # Match whole ref suffixes: bare digits can occur by chance in a random placeholder.
        for value in ("LEAKED", ":e90210", ":e7\""):
            self.assertNotIn(value, encoded)
        self.assertEqual(result["snapshot_id"], "s1")
        self.assertEqual([child.get("ref_id") for child in result["tree"]["children"]],
                         ["@s1:e1", None, "@s1:e2"])
        self.assertEqual(refs, {"@s1:e1": "@sLEAKED0SECRET0BYTES:e90210",
                                "@s1:e2": "@sLEAKED0SECRET0BYTES:e7"})
        again, refs = projector.project(raw, "app")
        self.assertEqual(again["snapshot_id"], "s2")
        self.assertEqual(set(refs), {"@s2:e1", "@s2:e2"})

    def test_foreign_malformed_and_duplicate_refs_fail_closed(self):
        for ref in ("@s456:e1", "@e1", "@s123:e0", "@s123:e1\n", "secret@example.com"):
            with self.subTest(ref=ref), self.assertRaises(PrivacyError):
                SnapshotProjector().project(snapshot({"role": "button", "ref_id": ref}), "app")
        with self.assertRaises(PrivacyError):
            SnapshotProjector().project(snapshot({"role": "window", "children": [
                {"role": "button", "ref_id": "@s123:e1"},
                {"role": "button", "ref_id": "@s123:e1"},
            ]}), "app")

    def test_malformed_and_oversized_observations_fail_closed(self):
        for tree in (None, [], {"role": 7}, {"role": "window", "children": "private secret"},
                     {"role": "window", "states": [True]},
                     {"role": "window", "available_actions": {"Click": True}}):
            raw = snapshot()
            raw["data"]["tree"] = tree
            with self.subTest(tree=tree), self.assertRaises(PrivacyError):
                SnapshotProjector().project(raw, "app")
        too_many = snapshot({"role": "window", "children": [{"role": "button"} for _ in range(MAX_NODES)]})
        with self.assertRaises(PrivacyError):
            SnapshotProjector().project(too_many, "app")

    def test_safe_label_configuration_is_deliberate_and_bounded(self):
        for labels in ("Save", [""], ["x" * 81], [1], ["<PRIVATE:1>"], ["Save"] * 129):
            with self.subTest(labels=labels), self.assertRaises(ValueError):
                SnapshotProjector(labels)


class JsonLimitTests(unittest.TestCase):
    def test_deep_cyclic_non_json_and_nonfinite_objects_are_rejected(self):
        cyclic = []
        cyclic.append(cyclic)
        deep = []
        for _ in range(40):
            deep = [deep]
        for raw in (cyclic, deep, object(), {1: "invalid key"}, float("nan"), float("inf"),
                    "x" * (MAX_STRING_LENGTH + 1), 2**200):
            with self.subTest(kind=type(raw)), self.assertRaises(PrivacyError):
                validate_json(raw)

    def test_total_encoded_size_is_bounded(self):
        with self.assertRaises(PrivacyError):
            validate_json(["é" * 1000], max_bytes=1000)


if __name__ == "__main__":
    unittest.main()
