"""Host-safe RTB placement and alert tests; no provider, SSH, or Slack traffic."""
import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ASSETS = Path(__file__).resolve().parents[1] / "shared-assets/claude/scripts"
SCRIPT = Path(os.environ.get("RTB_SCRIPT_UNDER_TEST", ASSETS / "remote-test-box.sh"))
LEASE = ASSETS / "rtb-pool-lease.py"

FIXTURE = r'''
source "$RTB_STATE/functions.sh"
pool_kind_set "$KIND"
hc() {
  case "$1 $2" in
    'server list') printf '%s\n' "$INVENTORY";;
    'image list') printf '%s\n' '[{"id":123,"labels":{},"disk_size":80}]';;
    'server enable-protection'|'server reset-password') :;;
    *) return 97;;
  esac
}
hcloud() {
  [ "$1 $2" = 'server create' ] || return 97
  local prev='' arg type='' loc='' fw='-'
  for arg in "$@"; do
    case "$prev" in --type) type=$arg;; --location) loc=$arg;; --firewall) fw=$arg;; esac
    prev=$arg
  done
  printf '%s %s %s\n' "$type" "$loc" "$fw" >> "$RTB_STATE/creates"
  if [ "$loc" = "$SUCCEEDS" ]; then return 0; fi
  if [ "$loc" = "$UNKNOWN" ]; then printf 'hcloud: %s\n' "$UNKNOWN_MSG" >&2; return 1; fi
  printf 'hcloud: error during placement (resource_unavailable)\n' >&2
  return 1
}
pool_image() { printf '123\n'; }
test_firewall_ensure() { :; }
box_ip() { printf '192.0.2.1\n'; }
write_box_pin() { IFS= read -r _; }
box_ssh_options() { [ "$MODE" != ephemeral ] || exit 42; } # provider success; stop before SSH/bootstrap
ssh() { :; }
pssh() { :; }
sleep() { :; }
pool_reset() { [ "$2 $3 $4 $5" = 'fresh 0 1967 NONE' ]; }
if [ "$MODE" = pool ]; then
  cmd_pool_create_slot 01
else
  owner_identity() { printf '%s\n' "$1"; }
  cmd_reap() { :; }
  owner_inv_file() { printf '%s\n' -; }
  count_boxes() { printf '0\n'; }
  all_box_names() { :; }
  lease() {
    printf '%s\n' "$*" >> "$RTB_STATE/lease-calls"
    case "$1" in
      acquire2) printf 'FALLBACK reservation\n'; return 3;;
      eph-name) [ "$REFUSE_NAME" = 0 ];;
      eph-resolve) :;;
      *) return 97;;
    esac
  }
  cmd_up --owner fixture-owner --branch fixture --priority p2 --no-pool --allow-ephemeral "$@"
fi
'''


class PlacementTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        # Source the functions/config without running dispatch; call the actual command entrypoints below.
        functions, marker, _ = SCRIPT.read_text().partition('\nsub="${1:-}"; shift || true')
        self.assertTrue(marker)
        (self.root / "functions.sh").write_text(functions.replace("\nmain() {\n", "\n", 1))
        stub = self.root / "hcloud"
        stub.write_text("#!/bin/sh\nexit 97\n") # fail closed if subprocesses try the provider
        stub.chmod(0o700)
        self.env = {"HOME": str(self.root), "PATH": f"{self.root}:{os.environ['PATH']}",
                    "RTB_STATE": str(self.root), "RTB_LEASE_PY": str(LEASE), "RTB_CREATE_LOCATION": "ash"}

    def pool_dir(self, kind):
        return self.root / ("pool" if kind == "browser" else "pool-cx33")

    def invoke(self, kind, mode, *, succeeds="", unknown="", unknown_msg="network timeout", inventory="[]",
               refuse_name=False, args=()):
        pool = self.pool_dir(kind)
        pool.mkdir(exist_ok=True)
        (pool / "baseline.manifest").write_text("fixture\n")
        (pool / "slot-01.force-replace.gen").write_text("1967\n")
        env = dict(self.env, RTB_POOL_KIND=kind, KIND=kind, MODE=mode, SUCCEEDS=succeeds, UNKNOWN=unknown,
                   UNKNOWN_MSG=unknown_msg, INVENTORY=inventory, REFUSE_NAME=str(int(refuse_name)))
        return subprocess.run(["/bin/bash", "-c", FIXTURE, "fixture", *args], env=env,
                              capture_output=True, text=True, timeout=15)

    def creates(self):
        path = self.root / "creates"
        return path.read_text().splitlines() if path.exists() else []

    def calls(self):
        return (self.root / "lease-calls").read_text().splitlines()

    def test_pool_browser_retries_in_order_and_registers_only_cx43(self):
        result = self.invoke("browser", "pool", succeeds="nbg1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.creates(), ["cx43 hel1 -", "cx43 fsn1 -", "cx43 nbg1 -"])
        self.assertRegex((self.pool_dir("browser") / "members").read_text(), r"^rtb-pool-01-\d{6}\n$")
        self.assertFalse((self.pool_dir("browser") / "pending/01.json").exists())

    def test_pool_test_enforces_cx33_and_firewall_across_retries(self):
        result = self.invoke("test", "pool")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.creates(), [f"cx33 {loc} heydonna-test-box-ssh-only" for loc in ("hel1", "fsn1", "nbg1")])
        self.assertIn("POOL_CREATE_REFUSED", result.stderr)
        self.assertFalse((self.pool_dir("test") / "members").exists())

    def test_pool_ambiguous_second_attempt_retains_custody_and_blocks_recreate(self):
        result = self.invoke("browser", "pool", unknown="fsn1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("outcome UNKNOWN", result.stderr)
        pending = json.loads((self.pool_dir("browser") / "pending/01.json").read_text())
        self.assertEqual((pending["attempt"], pending["state"], pending["location"]), (2, "unknown", "fsn1"))
        self.assertNotEqual(self.invoke("browser", "pool").returncode, 0)
        self.assertEqual(self.creates(), ["cx43 hel1 -", "cx43 fsn1 -"])

    def test_pool_surviving_provider_server_blocks_create(self):
        result = self.invoke("browser", "pool", inventory='[{"id":42}]')
        self.assertIn("not verified empty at provider", result.stderr)
        self.assertEqual(self.creates(), [])

    def test_ephemeral_retries_cx43_and_no_fallback_does_not_pin_location(self):
        result = self.invoke("browser", "ephemeral", succeeds="nbg1", args=("--no-fallback",))
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertEqual(self.creates(), ["cx43 hel1 -", "cx43 fsn1 -", "cx43 nbg1 -"])
        self.assertEqual(sum(line.startswith("eph-name ") for line in self.calls()), 1)
        self.assertIn("eph-resolve reservation created", self.calls())

    def test_ephemeral_test_defaults_to_cx33_and_drops_only_after_all_rejections(self):
        result = self.invoke("test", "ephemeral")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("TYPE_UNAVAILABLE type=cx33", result.stderr)
        self.assertEqual(self.creates(), [f"cx33 {loc} heydonna-test-box-ssh-only" for loc in ("hel1", "fsn1", "nbg1")])
        self.assertIn("eph-resolve reservation dropped", self.calls())

    def test_ephemeral_generic_placement_error_stops_and_retains_reservation(self):
        result = self.invoke("browser", "ephemeral", unknown="fsn1", unknown_msg="error during placement")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("reservation retained", result.stderr)
        self.assertNotIn("unbound variable", result.stderr)
        self.assertEqual(self.creates(), ["cx43 hel1 -", "cx43 fsn1 -"])
        self.assertFalse(any(line.startswith("eph-resolve ") for line in self.calls()))

    def test_ephemeral_refuses_provider_dispatch_without_named_reservation(self):
        result = self.invoke("test", "ephemeral", refuse_name=True)
        self.assertIn("identity not recorded", result.stderr)
        self.assertEqual(self.creates(), [])

    def test_banned_type_never_reaches_provider(self):
        for banned in ("ccx33", "cpx41", "cx53", "cx23"):
            with self.subTest(banned=banned):
                result = self.invoke("browser", "ephemeral", args=("--type", banned))
                self.assertIn("SERVER_TYPE_BANNED", result.stderr)
        self.assertEqual(self.creates(), [])

    def alerts(self, kind, box, state="create_failed", now=100_000):
        code = r'''
source "$RTB_STATE/functions.sh"
pool_kind_set "$1"
now="$4"
date() { printf '%s\n' "$now"; } # use fixed time in each independent caller
pool_stuck_alert "$2" "$3" placement
'''
        env = dict(self.env, RTB_ALERT_POST=str(self.root / "post"))
        return subprocess.run(["/bin/bash", "-c", code, "fixture", kind, box, state, str(now)], env=env,
                              capture_output=True, text=True, timeout=10, check=True)

    def poster(self):
        poster = self.root / "post"
        poster.write_text('#!/bin/sh\nprintf "%s\\n" "$3" >> "$RTB_STATE/posts"\n')
        poster.chmod(0o700)
        return self.root / "posts"

    def test_create_failed_dedups_concurrent_names_per_pool_for_one_hour(self):
        posts = self.poster()
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as workers:
            list(workers.map(lambda i: self.alerts("browser", f"rtb-pool-08-00000{i}"), range(6)))
        self.alerts("browser", "rtb-pool-06-000000", now=103_599)
        self.alerts("test", "rtb-tpool-08-000000", now=100_000)
        msgs = posts.read_text().splitlines()
        self.assertEqual(len(msgs), 2, msgs)
        self.assertIn("pool=browser state=create_failed", msgs[0])
        self.assertIn("pool=test state=create_failed", msgs[1])
        self.alerts("browser", "rtb-pool-01-000000", now=103_600)
        self.assertEqual(len(posts.read_text().splitlines()), 3)

    def test_other_stuck_states_still_dedup_per_box(self):
        posts = self.poster()
        for box in ("box-one", "box-two", "box-one"):
            self.alerts("browser", box, state="broken")
        self.assertEqual([line.split()[2] for line in posts.read_text().splitlines()], ["box=box-one", "box=box-two"])


if __name__ == "__main__":
    unittest.main()
