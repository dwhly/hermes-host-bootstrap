#!/bin/bash
# Tests for scripts/fleet-watch with fake herdr/systemctl/journalctl (Linux + macOS bash 3.2).
set -u
D=$(cd "$(dirname "$0")/.." && pwd); FW="$D/scripts/fleet-watch"; T=$(mktemp -d); B="$T/bin"; mkdir -p "$B"
fail=0; chk() { if eval "$2"; then echo "PASS $1"; else echo "FAIL $1"; fail=1; fi; }
# fake herdr: pane state from files $T/pane.<id>.fg (foreground cmdlines) and $T/pane.<id>.agent
cat > "$B/herdr" <<EOF
#!/bin/bash
shift 2; cmd="\$1 \$2"; shift 2
case "\$cmd" in
  "pane get") [ -f "$T/pane.\$1.fg" ] || exit 1; a=\$(cat "$T/pane.\$1.agent" 2>/dev/null); printf '{"result":{"pane":{"agent":%s}}}' "\${a:-null}";;
  "pane process-info") f="$T/pane.\$2.fg"; jq -Rn '[inputs|{cmdline:.}] | {result:{process_info:{foreground_processes:.}}}' < "\$f";;
  "pane read") echo "last line of \$1";;
  "pane close") rm -f "$T/pane.\$1.fg"; echo closed >> "$T/closed";;
esac
EOF
cat > "$B/systemctl" <<EOF
#!/bin/bash
[ "\$1" = --user ] && { echo inactive; exit 3; }
case "\$1" in is-active) cat "$T/unit.state" 2>/dev/null || echo inactive;;
  show) case "\$4" in Result) echo exit-code;; ExecMainStatus) echo 3;; LoadState) echo loaded;; esac;; esac
EOF
printf '#!/bin/bash\necho "job log line"\n' > "$B/journalctl"; chmod +x "$B"/*
export PATH="$B:$PATH" HOME="$T"
# done
( sleep 2; touch "$T/x.done" ) & out=$("$FW" done "$T/x.done" --every 1 --max 10); chk "done: waits then reports" 'echo "$out" | grep -q "^DONE done"'
# pid
sleep 2 & p=$!; out=$("$FW" pid $p --every 1 --max 10); chk "pid: reports exit" 'echo "$out" | grep -q "^DONE pid $p"'
# timeout
out=$("$FW" done "$T/never" --every 1 --max 2); rc=$?; chk "timeout: exit 2 + TIMEOUT" '[ $rc = 2 ] && echo "$out" | grep -q ^TIMEOUT'
# unit
echo active > "$T/unit.state"; ( sleep 2; echo failed > "$T/unit.state" ) & out=$("$FW" unit job1 --every 1 --max 10)
chk "unit: result + exit code" 'echo "$out" | grep -q "^DONE unit job1 result=exit-code exit=3"'
chk "unit: journal tail shown" 'echo "$out" | grep -q "job log line"'
# pane: busy -> shell, closed
printf 'codex exec foo\n' > "$T/pane.w1:p1.fg"; ( sleep 2; printf '/usr/bin/zsh\n' > "$T/pane.w1:p1.fg" ) &
out=$("$FW" pane w1:p1 --close --every 1 --max 10); chk "pane: busy then idle" 'echo "$out" | grep -q "^DONE pane w1:p1"'
chk "pane: closed after idle" 'grep -q closed "$T/closed" 2>/dev/null'
# pane: tail -f counts as idle
printf 'tail -f /x/review.log\n' > "$T/pane.w1:p2.fg"; out=$("$FW" pane w1:p2 --every 1 --max 5); chk "pane: tail -f viewer is idle" 'echo "$out" | grep -q ^DONE'
# pane: still busy -> timeout, not closed
rm -f "$T/closed"; printf 'bash run.sh\nsleep 10\n' > "$T/pane.w1:p3.fg"; out=$("$FW" pane w1:p3 --close --every 1 --max 2); rc=$?
chk "pane: busy pane times out" '[ $rc = 2 ]'; chk "pane: busy pane never closed" '[ ! -f "$T/closed" ]'
# pane: agent pane never closed
printf '/bin/zsh\n' > "$T/pane.w1:p4.fg"; echo '"hermes"' > "$T/pane.w1:p4.agent"; out=$("$FW" pane w1:p4 --close --every 1 --max 5)
chk "pane: agent pane not closed" 'echo "$out" | grep -q "not closed" && [ -f "$T/pane.w1:p4.fg" ]'
# pane: unknown pane is an error, not a false DONE
out=$("$FW" pane w9:p9 --every 1 --max 2); rc=$?; chk "pane: unknown pane errors" '[ $rc = 66 ]'
# unit without systemd
M="$T/min"; mkdir -p "$M"; for c in bash date sed grep cat sleep dirname; do ln -s "$(command -v $c)" "$M/$c"; done
out=$(PATH="$M" "$M/bash" "$FW" unit job1 --max 2); rc=$?; chk "unit: no systemd is a clear error" '[ $rc = 65 ] && echo "$out" | grep -q "needs systemctl"'
rm -rf "$T"; exit $fail
