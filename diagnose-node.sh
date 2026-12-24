#!/usr/bin/env bash
# diagnose-node.sh — Fast read-only diagnostic for Fleet v2 Worker Node model listing issues
set -u

echo "=== 1. OLLAMA PROCESSES ==="
pgrep -af ollama || echo "(no ollama process running)"

echo ""
echo "=== 2. LISTENING PORTS (11434 & 9100) ==="
ss -tlnp 2>/dev/null | grep -E ":(11434|9100)[[:space:]]" || echo "(nothing listening on 11434 or 9100)"

echo ""
echo "=== 3. SYSTEMD OLLAMA SERVICE & DROP-INS ==="
systemctl is-active ollama.service 2>/dev/null || echo "system ollama.service: inactive/missing"
systemctl --user is-active ollama.service 2>/dev/null || echo "user ollama.service: inactive/missing"
ls -la /etc/systemd/system/ollama.service.d/ 2>/dev/null || true

echo ""
echo "=== 4. DIRECT OLLAMA HTTP PROBE ==="
echo "OLLAMA_HOST env: ${OLLAMA_HOST:-<unset>}"
for u in "http://127.0.0.1:11434" $(ss -tln 2>/dev/null | awk '/:11434[[:space:]]/ && $4 !~ /0\.0\.0\.0|\*/ {print "http://"$4}'); do
  echo -n "  GET ${u}/api/tags -> "
  curl -sS -m 2 "${u}/api/tags" | python3 -c "import sys,json; d=json.load(sys.stdin); print([m['name'] for m in d.get('models',[])])" 2>&1 || echo "FAILED"
done

echo ""
echo "=== 5. FLEET-NODE-AGENT SERVICE ==="
systemctl --user status fleet-node-agent.service --no-pager -n 10 2>&1 || true

echo ""
echo "=== 6. NODE AGENT /v1/status ==="
curl -sS -m 2 "http://127.0.0.1:9100/v1/status?peers=0" | python3 -c "import sys,json; d=json.load(sys.stdin); print('node_id:', d.get('node_id'), '| ollama:', d.get('ollama'))" 2>&1 || echo "FAILED to reach http://127.0.0.1:9100"

echo ""
echo "=== 7. TOKEN & WIDGET LOG ==="
[[ -f "${HOME}/.config/fleet-v2/node.token" ]] && echo "node.token: PRESENT" || echo "node.token: MISSING"
tail -n 10 "${HOME}/.cache/fleet-tray.log" 2>/dev/null || true
