#!/bin/bash
# Tests for scripts/fleet-watch. Fake herdr/systemctl/journalctl; REAL shell processes stand in for strips,
# because idle detection reads the shell's children. Runs on Linux and macOS bash 3.2.
set -u
D=$(cd "$(dirname "$0")/.." && pwd); FW="$D/scripts/fleet-watch"; T=$(mktemp -d); B="$T/bin"; mkdir -p "$B"
fail=0; chk() { if eval "$2"; then echo "PASS $1"; else echo "FAIL $1"; fail=1; fi; }
pids=""; cleanup() { for p in $pids; do pkill -P $p 2>/dev/null; kill $p 2>/dev/null; done; rm -rf "$T"; }; trap cleanup EXIT
# strip <id> <bash -c script>: start a real "shell" for pane <id>
strip() { mkfifo "$T/fifo.$1"; F="$T/fifo.$1" bash -c "$2" >/dev/null 2>&1 & echo $! > "$T/pane.$1.pid"; pids="$pids $!"; sleep 0.5; }
# shell(): an interactive bash at its prompt ON A REAL TERMINAL (script(1) makes the pty), like a herdr strip
shell() {
  mkfifo "$T/fifo.$1"
  if [ "$(uname)" = Darwin ]; then ( exec 3<>"$T/fifo.$1"; exec script -q /dev/null bash -i <&3 ) >/dev/null 2>&1 &
  else ( exec 3<>"$T/fifo.$1"; exec script -qfc "bash -i" /dev/null <&3 ) >/dev/null 2>&1 & fi
  local sp=$! b=""; pids="$pids $sp"
  for _ in 1 2 3 4 5 6 7 8 9 10; do sleep 0.3; b=$(pgrep -P $sp -x bash | head -1); [ -n "$b" ] && break; done
  echo "$b" > "$T/pane.$1.pid"; sleep 0.5
}
# a shell waiting at its prompt: an interactive `bash` (bare argv) blocked reading its terminal, no child process
type_in() { echo "$2" > "$T/fifo.$1"; sleep 0.8; }   # type a command at strip <id>'s prompt

cat > "$B/herdr" <<EOF
#!/bin/bash
[ -f "$T/herdr.fail" ] && exit 1
shift 2; cmd="\$1 \$2"; shift 2
case "\$cmd" in
  "pane get") f="$T/pane.\$1.pid"; [ -f "\$f" ] || exit 1
              if [ -f "$T/pane.\$1.broken" ]; then echo '{"result":{}}'; exit 0; fi
              a=\$(cat "$T/pane.\$1.agent" 2>/dev/null); printf '{"result":{"pane":{"pane_id":"%s","agent":%s}}}' "\$1" "\${a:-null}";;
  "pane list") printf '{"result":{"panes":['; s=""; for f in "$T"/pane.*.pid; do [ -f "\$f" ] || continue; i=\${f#$T/pane.}; i=\${i%.pid}; printf '%s{"pane_id":"%s"}' "\$s" "\$i"; s=,; done; printf ']}}';;
  "pane process-info") printf '{"result":{"process_info":{"shell_pid":%s}}}' "\$(cat "$T/pane.\$2.pid")";;
  "pane read") echo "last line of \$1";;
  "pane close") [ -f "$T/close.fail" ] && exit 1; p=\$(cat "$T/pane.\$1.pid"); rm -f "$T/pane.\$1.pid"; kill \$p 2>/dev/null; echo "\$1" >> "$T/closed";;
esac
EOF
cat > "$B/systemctl" <<EOF
#!/bin/bash
[ -f "$T/systemd.down" ] && exit 1
pre=unit; [ "\$1" = --user ] && { pre=uunit; shift; }
[ "\$1" = show ] || exit 1
f="$T/\$pre.\$2.\$4"; [ -f "$T/\$pre.\$2.LoadState" ] || { [ "\$4" = LoadState ] && echo not-found; exit 0; }
cat "\$f" 2>/dev/null; exit 0
EOF
cat > "$B/journalctl" <<EOF
#!/bin/bash
# only answers for the invocation-id query, so a test fails if fleet-watch reads other runs' logs
case " \$* " in *"INVOCATION_ID=inv-"*) cat "$T/journal" 2>/dev/null;; esac
EOF
chmod +x "$B"/*; export PATH="$B:$PATH" HOME="$T"
unit() { echo loaded > "$T/unit.$1.LoadState"; echo "$2" > "$T/unit.$1.ActiveState"; echo inv-$1 > "$T/unit.$1.InvocationID"; }
finals() { echo "$1" | grep -cE '^(DONE|TIMEOUT|ERROR) '; }

# ── done / pid / options ──
( sleep 2; touch "$T/x.done" ) & out=$("$FW" done "$T/x.done" --every 1 --max 10); rc=$?
chk "done: waits, DONE, exit 0, one final line" '[ $rc = 0 ] && echo "$out" | grep -q "^DONE done" && [ $(finals "$out") = 1 ]'
sleep 2 & p=$!; out=$("$FW" pid $p --every 1 --max 10); chk "pid: DONE when it exits" 'echo "$out" | grep -q "^DONE pid $p"'
out=$("$FW" pid 999999 --max 2); rc=$?; chk "pid: not running is ERROR 66" '[ $rc = 66 ] && echo "$out" | grep -q ^ERROR'
s=$(date +%s); out=$("$FW" done "$T/never" --every 5 --max 1); rc=$?; e=$(( $(date +%s) - s ))
chk "timeout: honours --max under a longer --every" '[ $rc = 2 ] && [ $e -le 2 ] && echo "$out" | grep -q ^TIMEOUT'
out=$("$FW" done "$T/x" --every); rc=$?; chk "usage: missing value is ERROR 64" '[ $rc = 64 ] && echo "$out" | grep -q ^ERROR'
out=$("$FW" done "$T/x" --close); rc=$?; chk "usage: --close only for pane" '[ $rc = 64 ]'

# ── unit ──
unit j1 active; echo exit-code > "$T/unit.j1.Result"; echo 3 > "$T/unit.j1.ExecMainStatus"; echo "job log line" > "$T/journal"
( sleep 2; echo failed > "$T/unit.j1.ActiveState" ) & out=$("$FW" unit j1 --every 1 --max 10)
chk "unit: failed -> result + exit code + log" 'echo "$out" | grep -q "^DONE unit j1 result=exit-code exit=3" && echo "$out" | grep -q "job log line"'
unit j2 deactivating; out=$("$FW" unit j2 --every 1 --max 2); rc=$?; chk "unit: deactivating keeps waiting" '[ $rc = 2 ]'
unit j3 active; ( sleep 2; rm -f "$T"/unit.j3.*; echo "j3.service: Deactivated successfully." > "$T/journal" ) &
out=$("$FW" unit j3 --every 1 --max 10); chk "unit: collected transient -> success from its own run" 'echo "$out" | grep -q "^DONE unit j3 result=success exit=0"'
out=$("$FW" unit nope --max 2); rc=$?; chk "unit: unknown unit is ERROR 66 (never DONE)" '[ $rc = 66 ]'
M="$T/min"; mkdir -p "$M"; for c in bash date sed grep cat sleep; do ln -s "$(command -v $c)" "$M/$c"; done
out=$(PATH="$M" "$M/bash" "$FW" unit j1 --max 2); rc=$?; chk "unit: no systemd is ERROR 65" '[ $rc = 65 ] && echo "$out" | grep -q "needs systemctl"'

# ── pane ──
shell a; type_in a 'sleep 3'                 # running job, then back at the prompt
out=$("$FW" pane a --close --every 1 --max 15); rc=$?
chk "pane: busy then idle -> DONE and closed" '[ $rc = 0 ] && echo "$out" | grep -q "^DONE pane a idle" && grep -qx a "$T/closed"'
echo x > "$T/log"; shell b; type_in b "tail -f $T/log"
out=$("$FW" pane b --every 1 --max 5); chk "pane: lone tail -f viewer counts as idle" 'echo "$out" | grep -q "^DONE pane b"'
strip c 'sleep 600; :'                                # a running job (shell has a child)
rm -f "$T/closed"; out=$("$FW" pane c --close --every 1 --max 2); rc=$?
chk "pane: running job times out and is never closed" '[ $rc = 2 ] && [ ! -f "$T/closed" ]'
strip d 'sleep 600 & sleep 600; :'                    # two children (background job + foreground)
out=$("$FW" pane d --every 1 --max 2); rc=$?; chk "pane: background job counts as busy" '[ $rc = 2 ]'
shell e; echo '"hermes"' > "$T/pane.e.agent"
out=$("$FW" pane e --close --every 1 --max 5); chk "pane: agent pane never closed" 'echo "$out" | grep -q "not closed: herdr reports agent=hermes" && [ -f "$T/pane.e.pid" ]'
shell f; touch "$T/pane.f.broken"
out=$("$FW" pane f --close --every 1 --max 5); chk "pane: unknown agent field never closed" 'echo "$out" | grep -q "not closed" && [ -f "$T/pane.f.pid" ]'
strip g 'sleep 600; :'; ( sleep 1; touch "$T/herdr.fail" ) &
out=$("$FW" pane g --every 1 --max 30); rc=$?; rm -f "$T/herdr.fail"
chk "pane: herdr failing is ERROR 3, never DONE" '[ $rc = 3 ] && ! echo "$out" | grep -q ^DONE'
out=$("$FW" pane zz --max 2); rc=$?; chk "pane: unknown pane is ERROR 66" '[ $rc = 66 ]'
strip h 'sleep 600; :'; ( sleep 1; p=$(cat "$T/pane.h.pid"); rm -f "$T/pane.h.pid"; kill $p ) &
out=$("$FW" pane h --every 1 --max 10); chk "pane: closed by someone else -> DONE" 'echo "$out" | grep -q "^DONE pane h closed by someone else"'
strip i 'exec sleep 600'                              # `exec job` replaces the shell: still running
rm -f "$T/closed"; out=$("$FW" pane i --close --every 1 --max 2); rc=$?
chk "pane: exec-replaced shell is busy, never closed" '[ $rc = 2 ] && [ ! -f "$T/closed" ]'
shell j; printf '#!/bin/bash\nexit 3\n' > "$B/pgrep"; chmod +x "$B/pgrep"; rm -f "$T/closed"
out=$("$FW" pane j --close --every 1 --max 30); rc=$?; rm -f "$B/pgrep"
chk "pane: pgrep failure is ERROR 3, never closed" '[ $rc = 3 ] && [ ! -f "$T/closed" ]'
shell k; touch "$T/close.fail"; out=$("$FW" pane k --close --every 1 --max 5); rc=$?; rm -f "$T/close.fail"
chk "pane: failed close is ERROR 4 with one final line" '[ $rc = 4 ] && [ $(finals "$out") = 1 ] && ! echo "$out" | grep -q ^DONE'
shell l; printf '#!/bin/bash\n[ "$4" = list ] && { echo "{\\"result\\":{\\"panes\\":[]}} BROKEN"; exit 0; }\nexit 1\n' > "$T/badherdr"
# malformed pane list while pane get fails: must be an error, not "closed by someone else"
mv "$B/herdr" "$B/herdr.real"; cp "$T/badherdr" "$B/herdr"; chmod +x "$B/herdr"; out=$("$FW" pane l --every 1 --max 30 2>&1); rc=$?
mv "$B/herdr.real" "$B/herdr"; chk "pane: malformed pane list is an error, never DONE" '! echo "$out" | grep -q ^DONE'
cp "$T/badherdr" "$B/herdr.bad"; mv "$B/herdr" "$B/herdr.real"; cp "$B/herdr.bad" "$B/herdr"; chmod +x "$B/herdr"
out=$("$FW" pane l --max 2 2>&1); rc=$?; mv "$B/herdr.real" "$B/herdr"
chk "pane: herdr unreadable at start is ERROR 3, not 66" '[ $rc = 3 ]'
strip n 'exec 3<>"$F"; exec bash <&3'; echo 'while :; do :; done' > "$T/fifo.n"; sleep 0.5   # bash reading a file/pipe
rm -f "$T/closed"; out=$("$FW" pane n --close --every 1 --max 2); rc=$?
chk "pane: shell reading a file (not a terminal) is busy" '[ $rc = 2 ] && [ ! -f "$T/closed" ]'
out=$("$FW" pid 0 --max 1); rc=$?; chk "pid: 0 rejected" '[ $rc = 64 ]'
out=$("$FW" done "$T/never" --max 08); rc=$?; chk "usage: leading-zero number rejected" '[ $rc = 64 ]'
out=$("$FW" done "$T/never" --max 9223372036854775808); rc=$?; chk "usage: overflowing number rejected" '[ $rc = 64 ]'
strip m 'exec bash -c "while :; do :; done"'           # exec into a busy non-interactive shell
rm -f "$T/closed"; out=$("$FW" pane m --close --every 1 --max 2); rc=$?
chk "pane: exec'd bash -c loop is busy, never closed" '[ $rc = 2 ] && [ ! -f "$T/closed" ]'
printf '#!/bin/bash\n[ "$1" = --user ] && exit 1\necho not-found\n' > "$B/systemctl.part"; cp "$B/systemctl" "$T/sc.save"; cp "$B/systemctl.part" "$B/systemctl"
out=$("$FW" unit ghost --max 2); rc=$?; cp "$T/sc.save" "$B/systemctl"
chk "unit: not found while one manager is silent is ERROR 3" '[ $rc = 3 ]'

# user-scope unit is watched even when a stale system unit of the same name exists
unit u1 inactive; echo loaded > "$T/uunit.u1.LoadState"; echo active > "$T/uunit.u1.ActiveState"; echo inv-u1 > "$T/uunit.u1.InvocationID"
echo success > "$T/uunit.u1.Result"; echo 0 > "$T/uunit.u1.ExecMainStatus"
( sleep 2; echo inactive > "$T/uunit.u1.ActiveState" ) & s0=$(date +%s); out=$("$FW" unit u1 --every 1 --max 10); e=$(( $(date +%s) - s0 ))
chk "unit: live user unit wins over stale system unit" 'echo "$out" | grep -q "^DONE unit u1 result=success" && [ $e -ge 2 ]'
touch "$T/systemd.down"; out=$("$FW" unit u1 --max 2); rc=$?; rm -f "$T/systemd.down"
chk "unit: systemd not answering is ERROR 3, not not-found" '[ $rc = 3 ]'
exit $fail
