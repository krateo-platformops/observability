The DDL files of krateo-platformops/showback at tag 0.15.0 (ddl/*.sql), unchanged. This is the first release without the price dictionary: its
definitions hold no credential, so a backup of its database needs no exceptTables. The engine renders {{database}}, {{raw_months}} and
{{zero_price_tenants}} in them at every start; tests/backup-failures-docker.py does the same for a database that must pass the credential check.
The migrations that showback applies in Go are not here.
