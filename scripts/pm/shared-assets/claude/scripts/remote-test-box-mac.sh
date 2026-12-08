# Sourced inside remote-test-box main after all common command definitions.
# Mac TEST only; no browser/QA/MoP or ephemeral override interception.
# One wire formatter for both providers. Provider values remain truthful.
rtb_up_output() {
  printf 'BOX=%s\nPROVIDER=%s\n' "$1" "$2"
  if [ -n "${7:-}" ]; then printf 'POOL_BOX=%s\nLEASE_GEN=%s\n' "$7" "$8"; fi
  printf 'IP=%s\nBRANCH=%s\n' "$3" "$4"
  [ "${9:-0}" != 1 ] || printf '%s\n' 'POOL_BORROWED=browser (cx43 lent to this test lease; `down` returns it browser-ready)'
  printf 'HEAD=%s\nEXPIRES_AT=%s\n' "$5" "$6"
}
mac_ssh() {
  ssh -i "$HOME/.ssh/id_ed25519_mac_runner" -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10 runner@192.168.68.108 \
    "export PATH=\$HOME/.local/bin:\$HOME/.local/lima/bin:\$PATH; $*"
}
mac_exec() {
  local box="$1"; shift
  [[ "$box" =~ ^rtb-mac-[0-9a-f]{32}$ ]] || return 2
  mac_ssh "if [ \"\$(docker inspect --format '{{.State.Running}}' $box 2>/dev/null)\" != true ]; then echo 'RTB_PREEMPTED: Mac lease missing or expired; acquire a new lease' >&2; exit 75; fi; expiry=\$(docker inspect --format '{{index .Config.Labels \"rtb.expires_at\"}}' $box) || exit 75; case \"\$expiry\" in ''|*[!0-9]*) echo 'UNAVAILABLE Mac lease expiry' >&2; exit 75;; esac; if [ \"\$expiry\" -le \"\$(date +%s)\" ]; then echo 'RTB_PREEMPTED: Mac lease expired' >&2; exit 75; fi; docker exec -i $(printf %q "$box") bash -c $(printf %q "$*")"
}
mac_down() {
  [[ "$1" =~ ^rtb-mac-[0-9a-f]{32}$ ]] || return 2
  # Source staging lives only in the container writable layer; removing it removes both.
  local labels owner='?' head='?'
  labels=$(mac_ssh "docker inspect --format '{{index .Config.Labels \"rtb.owner\"}} {{index .Config.Labels \"rtb.head\"}}' $(printf %q "$1")" 2>/dev/null) || labels=''
  read -r owner head <<<"$labels"; owner="${owner:-?}"; head="${head:-?}"
  mac_ssh "docker info >/dev/null 2>&1 || exit 1; if ! docker container inspect $(printf %q "$1") >/dev/null 2>&1; then echo 'RTB_DOWN_RELEASED (already removed)' >&2; exit 0; fi; docker rm -f -v $(printf %q "$1") >/dev/null" || return $?
  if type -t rtb_provider_receipt >/dev/null 2>&1; then
    rtb_provider_receipt mac mac "$owner" "$head" "" released || log 'provider receipt unavailable'
  fi
}
# Import complete reachable history, not credentials or a host source mount.
# The container-local origin makes the shared redgreen fetch/checkout contract work.
mac_seed_ref() {
  local box="$1" ref="$2" sha
  # Box-side tests-only commits and refs already pinned by up need no import.
  mac_exec "$box" "git -C /w rev-parse --verify $(printf %q "$ref^{commit}") >/dev/null 2>&1" </dev/null && return 0
  sha=$(git rev-parse --verify "$ref^{commit}") || { echo "UNAVAILABLE git_ref=$ref" >&2; return 75; }
  if ! mac_exec "$box" "git -C /w cat-file -e $sha^{commit}" </dev/null 2>/dev/null; then
    printf '%s\n' "$sha" | git pack-objects --revs --stdout | mac_exec "$box" 'cd /w && git unpack-objects -q' || return 75
  fi
  local target="refs/rtb-seed/$sha"
  case "$ref" in origin/*) target="refs/remotes/$ref";; refs/*) target="$ref";; esac
  mac_exec "$box" "cd /w && git update-ref $(printf %q "$target") $sha" || return 75
}
mac_up() (
  local owner='' branch='' head='' pr='' ttl=60m dry=0 arg value box rc install_deps=0 requested="${RTB_REQUESTED_PROVIDER:-${PROVIDER:-auto}}"
  [ -z "${RTB_QA_HEAD:-}${RTB_QA_POOL:-}" ] && [ "${RTB_POOL_KIND:-test}" != browser ] && [ "${RTB_EPHEMERAL:-0}" != 1 ] || return 75
  while [ $# -gt 0 ]; do
    arg="$1"; shift
    case "$arg" in
      --dry-run) dry=1;;
      --no-ephemeral|--no-fallback) :;;
      --owner|--branch|--head|--pr|--ttl|--priority|--provider|--wait)
        [ $# -gt 0 ] || return 2; value="$1"; shift
        case "$arg" in --owner) owner="$value";; --branch) branch="$value";; --head) head="$value";; --pr) pr="$value";; --ttl) ttl="$value";; esac;;
      *) echo "MAC_UNAVAILABLE unsupported_option=$arg" >&2; return 75;;
    esac
  done
  [ -n "$owner" ] || return 2
  [[ "$ttl" =~ ^[1-9][0-9]*[mh]$ ]] || { echo 'Mac --ttl requires positive minutes (m) or hours (h)' >&2; return 2; }
  local ttl_seconds=$(( ${ttl%?} * 60 ))
  [[ "$ttl" != *h ]] || ttl_seconds=$((ttl_seconds * 60))
  case "$owner" in qa-*) return 75;; esac
  [ -z "$pr" ] || branch=$(gh pr view "$pr" --json headRefName --jq .headRefName) || return 75
  [ -n "$branch$head" ] || return 2
  [ -z "$branch" ] || git check-ref-format --branch "$branch" >/dev/null || return 2
  local shallow=
  [ "$(git rev-parse --is-shallow-repository)" != true ] || shallow=--unshallow
  git fetch -q ${shallow:+$shallow} origin '+refs/heads/main:refs/remotes/origin/main' || { echo 'UNAVAILABLE fetching main history' >&2; return 75; }
  if [ -n "$branch" ]; then
    git fetch -q origin "+refs/heads/$branch:refs/remotes/origin/$branch" || { echo 'UNAVAILABLE fetching branch history' >&2; return 75; }
  fi
  if [ -z "$head" ]; then
    head=$(git rev-parse --verify "refs/remotes/origin/$branch^{commit}") || return 75
  else
    [[ "$head" =~ ^[0-9a-f]{40}$ ]] || { echo 'UNAVAILABLE --head requires an exact 40-hex commit' >&2; return 2; }
    git fetch -q origin "$head" || { echo 'UNAVAILABLE fetching requested head' >&2; return 75; }
    head=$(git rev-parse --verify 'FETCH_HEAD^{commit}') || return 75
  fi
  [[ "$head" =~ ^[0-9a-f]{40}$ ]] || return 2
  if [ "$dry" = 1 ]; then
    printf 'PROVIDER=mac HEAD=%s CAP=3 MEMORY=5g FALLBACK=hetzner STAGING=container-only\n' "$head"; return 0
  fi
  local lock_hash expires
  expires=$(( $(date +%s) + ttl_seconds ))
  lock_hash=$(git show "$head:bun.lock" | shasum -a 256) || return 75
  lock_hash=${lock_hash%% *}
  box=rtb-mac-$(python3 -I -c 'import uuid; print(uuid.uuid4().hex)')
  # Atomic, host-wide capacity check + reservation; includes preparing/stopped containers.
  mac_ssh "python3 - $(printf %q "$box") $(printf %q "${lock_hash:0:12}") $ttl_seconds $(printf %q "$owner") $head $(printf %q "${branch:-rtb-$head}") $(printf %q "${pr:-?}")" <<'PY'
import fcntl, os, subprocess, sys, time
with open(os.path.expanduser('~/.rtb-mac-provider.lock'), 'a') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    names = subprocess.check_output(['docker','ps','-aq','--filter','label=rtb.provider=mac'], text=True).split()
    for name in names[:]:
        try:
            expiry = int(subprocess.check_output(['docker','inspect','--format','{{index .Config.Labels "rtb.expires_at"}}',name], text=True))
        except (ValueError, subprocess.CalledProcessError):
            continue  # Legacy/unknown ownership stays counted; never infer expiry from age.
        if 0 < expiry <= time.time():
            if subprocess.call(['docker','rm','-f','-v',name], stdout=subprocess.DEVNULL) == 0:
                names.remove(name)
    if len(names) >= 3:
        print('MAC_UNAVAILABLE busy leases=' + str(len(names)), file=sys.stderr)
        sys.exit(75)
    image = 'heydonna-testbox:main-' + sys.argv[2]
    if subprocess.call(['docker','image','inspect',image], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL):
        image = 'heydonna-testbox:main'
    rc = subprocess.call(['docker','create','--name',sys.argv[1],'--label','rtb.provider=mac','--label','rtb.owner='+sys.argv[4],'--label','rtb.head='+sys.argv[5],'--label','rtb.branch='+(sys.argv[6] if len(sys.argv)>6 else '?'),'--label','rtb.pr='+(sys.argv[7] if len(sys.argv)>7 else '?'),'--label','rtb.expires_at='+str(int(time.time())+int(sys.argv[3])),'--memory=5g','--memory-swap=5g','--cpus=4','--workdir','/w',image,'sleep','infinity'], stdout=subprocess.DEVNULL)
    if rc == 0:
        # UUID-bound expiry also removes abandoned preparation/source; never targets a successor.
        watchdog = 'import subprocess,sys,time; time.sleep(int(sys.argv[2])); subprocess.call(["docker","rm","-f","-v",sys.argv[1]])'
        subprocess.Popen([sys.executable,'-c',watchdog,sys.argv[1],sys.argv[3]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    sys.exit(rc)
PY
  rc=$?; [ "$rc" = 0 ] || { echo "MAC_UNAVAILABLE capacity_or_transport rc=$rc" >&2; return 75; }
  trap 'mac_down "$box" >&2' EXIT
  mac_ssh "docker start $box >/dev/null" || return 75
  local image_root
  image_root=$(mac_exec "$box" 'if [ -d /main/node_modules ] && [ -f /main/bun.lock ]; then printf /main; else printf /w; fi') || return 75
  case "$image_root" in /main|/w) ;; *) return 75;; esac
  # Compare the actual dependency inputs baked alongside node_modules, before overlaying source.
  for arg in bun.lock package.json; do
    value=$(git show "$head:$arg" | shasum -a 256) || return 75
    value=${value%% *}
    local actual
    actual=$(mac_exec "$box" "sha256sum $image_root/$arg") || return 75
    [ "$value" = "${actual%% *}" ] || install_deps=1
  done
  # Hash-tagged images keep refreshed deps in /main; normalize into the private /w workspace.
  if [ "$image_root" = /main ]; then
    mac_exec "$box" 'python3 -I -c '\''import pathlib,shutil; p=pathlib.Path("/w/node_modules"); shutil.rmtree(p) if p.exists() else None; shutil.move("/main/node_modules", "/w/node_modules")'\''' || return 75
  fi
  # Remove image source, preserving only dependencies. No Mac-host source directory is created.
  mac_exec "$box" "python3 -I -c 'import pathlib,shutil; [(shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()) for p in pathlib.Path(\"/w\").iterdir() if p.name != \"node_modules\"]'" || return 75
  git archive "$head" | mac_ssh "docker cp - $box:/w" || return 75
  # Transfer full reachable history for the exact leased head.
  printf '%s\n' "$head" | git pack-objects --revs --stdout | mac_exec "$box" 'git init -q /w && cd /w && git unpack-objects -q' || return 75
  mac_exec "$box" "cd /w && git checkout -q -f --detach $head && test \"\$(git rev-parse HEAD)\" = $head && mkdir -p /work && ln -s /w /work/heydonna-app" || return 75
  # Keep the exact leased head on a named branch, as on Hetzner. origin is
  # container-local and read-only to callers; no host or GitHub credentials.
  local remote_branch="$branch"
  [ -n "$branch" ] || branch="rtb-$head"
  git check-ref-format --branch "$branch" >/dev/null || return 2
  mac_seed_ref "$box" origin/main || return $?
  [ -z "$remote_branch" ] || mac_seed_ref "$box" "origin/$remote_branch" || return $?
  local mirror_branch=':'
  [ -z "$remote_branch" ] || mirror_branch="git --git-dir=/rtb-origin update-ref $(printf %q "refs/heads/$remote_branch") \$(git rev-parse $(printf %q "refs/remotes/origin/$remote_branch"))"
  mac_exec "$box" "set -e; cd /w; git checkout -q -B $(printf %q "$branch") $head; printf '%s\\n' $(printf %q "$branch") > /root/.rtb-branch; git clone -q --mirror --no-hardlinks /w /rtb-origin; git --git-dir=/rtb-origin update-ref refs/heads/main \"\$(git rev-parse refs/remotes/origin/main)\"; $mirror_branch; git remote add origin /rtb-origin" || { echo 'MAC_UNAVAILABLE git_origin_failed' >&2; return 75; }
  if [ "$install_deps" = 1 ]; then mac_exec "$box" ': > /root/.rtb-deps-lockhash' || return 75; fi
  lease_deps_cmd mac | mac_exec "$box" 'cd /w && bash -s' >&2 || { echo 'MAC_UNAVAILABLE dependency_install_failed' >&2; return 75; }
  mac_exec "$box" 'cd /w && node scripts/generate-docs-context.mjs' >&2 || return 75
  local bound_head
  bound_head=$(mac_exec "$box" 'git -C /w rev-parse --verify HEAD') || { echo 'UNAVAILABLE reading bound HEAD' >&2; return 75; }
  [ "$bound_head" = "$head" ] || { echo 'UNAVAILABLE bound HEAD mismatch' >&2; return 75; }
  trap - EXIT
  rtb_provider_receipt "$requested" mac "$owner" "$bound_head" "" acquired || log 'provider receipt unavailable'
  rtb_up_output "$box" mac 192.168.68.108 "$branch" "$bound_head" "$expires"
)
# The same repository-scoped deploy key as Hetzner, delivered only to the
# container RAM disk when sync/push is explicitly requested. Never a user token.
mac_mint_token_to_box() {
  local box="$1"
  [ -r "$DEPLOY_KEY" ] || { echo 'UNAVAILABLE repository deploy key' >&2; return 75; }
  mac_exec "$box" "umask 077; cat > /dev/shm/rtb_key && git -C /w config core.sshCommand 'ssh -i /dev/shm/rtb_key -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new' && git -C /w remote set-url origin git@github.com:$REPO.git" < "$DEPLOY_KEY"
}
mac_list() (
  # Present Mac inventory to the same table renderer; no Hetzner ledger writes.
  CAP=3; POOL_DIR=/nonexistent-rtb-mac-pool
  pool_kind_set() { :; }
  inventory() {
    mac_ssh "bash -c 'ids=\$(docker ps -aq --filter label=rtb.provider=mac) || exit; if [ -n \"\$ids\" ]; then docker inspect \$ids; else printf \"[]\"; fi'" | python3 -I -c '
import json,re,sys
rows=[]
for d in json.load(sys.stdin):
 l=d["Config"]["Labels"]
 created=re.sub(r"(\.\d{6})\d+(?=Z$)", r"\1", d["Created"])
 rows.append({"name":d["Name"].lstrip("/"),"server_type":{"name":"mac"},"created":created,"labels":{"owner":l.get("rtb.owner","?"),"pr":l.get("rtb.pr","?"),"branch":l.get("rtb.branch","?"),"expires_at":l["rtb.expires_at"]}})
print(json.dumps(rows))'
  }
  cmd_list
)
mac_provider_dispatch() {
  local sub="$1"; shift
  if [ "$sub" = list ]; then mac_list; return $?; fi
  if [[ "${1:-}" =~ ^rtb-mac-[0-9a-f]{32}$ ]]; then
    # Reuse the existing run/run-file/typecheck implementation, changing transport only.
    # Use the common .nvmrc selector and wrappers; only the resource profile
    # differs for the approved 5 GiB container, never the command semantics.
    RTB_BORROW_PROFILE='RTB_NODE_HEAP_MB=4096; export VITEST_MAX_FORKS=1;'
    # Same full --check-all coverage, split more finely to fit the 5 GiB cap.
    # Explicit caller options still override these provider resource defaults.
    RTB_TYPECHECK_SHARDS=6; RTB_TYPECHECK_TESTS_HEAP=4096
    boxpath_set
    frssh() { mac_exec "$@"; }
    logs_rssh() { mac_exec "$@"; }
    mint_token_to_box() { mac_mint_token_to_box "$@"; }
    case "$sub" in
      run) cmd_run "$@";; run-file) cmd_run_file "$@";; typecheck) cmd_typecheck "$@";;
      redgreen)
        local box="$1" arg prev='' base=origin/main ref=''
        for arg in "${@:2}"; do
          case "$prev" in --base) base="$arg";; --red-ref) ref="$arg";; esac
          prev="$arg"
        done
        mac_seed_ref "$box" "$base" || return $?
        [ -z "$ref" ] || mac_seed_ref "$box" "$ref" || return $?
        cmd_redgreen "$@";;
      sync) cmd_sync "$@";; revert-base) cmd_revert_base "$@";; push) cmd_push "$@";;
      push-file) cmd_push_file "$@";; fetch-tar) cmd_fetch_tar "$@";;
      ip) printf '%s\n' 192.168.68.108;;
      status) cmd_status "$@";; down) mac_down "$1";;
      *) echo "Mac lease: unsupported command $sub" >&2; return 2;;
    esac
    return $?
  fi
  return 76
}
