The DDL files of krateo-platformops/showback at tag 0.13.3 (ddl/*.sql), unchanged. The showback engine renders {{database}}, {{raw_months}},
{{zero_price_tenants}} and {{source_auth}} in them at every start; tests/backup-restore-fresh-docker.py does the same, to test the restore of a platform
whose showback database has the real tables, views, refreshable views and price dictionary. The migrations that showback applies in Go
(019, 020, 023) are not here.
