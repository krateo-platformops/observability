{{- /*
  The SHA-256 of every password this chart's dependency has published as a default (clickstack 3.8.0's clickstack.secrets:
  CLICKHOUSE_PASSWORD, CLICKHOUSE_APP_PASSWORD and MONGODB_PASSWORD), and of the empty string. Hashes, never the passwords: a
  generated Secret whose stored password hashes to one of these is rotated, and otelCredentials.password is refused if it does.
  tests/no-published-passwords.py recomputes this list from the vendored chart's own values and fails when it differs.
*/ -}}
{{- define "krateo-observability.publishedPasswordHashes" -}}
- 708e9d4e128c88b1c133982fe891de693ef53453c04b6339c89d46b09244f16d
- db374ec199311917ec25ea9620a580dad3525f833ee757f39a80b4393809566a
- e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855
{{- end -}}
