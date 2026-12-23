#!/usr/bin/env bash
# CI only: a throwaway certificate authority, a certificate for 10.0.2.2 (the host, seen from the emulator)
# and a PAPER Kestrel serving with it. Nothing here is committed or shipped in the release APK.
set -euo pipefail
work=$(mktemp -d)
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=Kestrel CI CA" \
  -keyout "$work/ca.key" -out "$work/ca.pem" \
  -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign"
openssl req -newkey rsa:2048 -nodes -subj "/CN=10.0.2.2" -keyout "$work/server.key" -out "$work/server.csr"
printf 'subjectAltName=IP:10.0.2.2,IP:127.0.0.1\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n' > "$work/ext"
openssl x509 -req -in "$work/server.csr" -CA "$work/ca.pem" -CAkey "$work/ca.key" -CAcreateserial \
  -days 2 -extfile "$work/ext" -out "$work/server.pem"
mkdir -p mobile/android/app/src/debug/res/raw
cp "$work/ca.pem" mobile/android/app/src/debug/res/raw/test_ca.pem

cat > "$work/config.yaml" <<YAML
mode: paper
dashboard: {enabled: true, tls_cert: $work/server.pem, tls_key: $work/server.key}
secrets: {backends: [env, docker], docker_secrets_dir: $work/secrets}
YAML
root=$PWD
(cd "$work" && nohup "$root/.venv/bin/bot" run > "$root/bot.log" 2>&1 &)
for _ in $(seq 60); do
  curl -fsk https://127.0.0.1:8443/hamza > /dev/null && exit 0
  sleep 1
done
cat "$root/bot.log"
exit 1
