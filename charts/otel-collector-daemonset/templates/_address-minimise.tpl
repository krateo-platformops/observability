{{/*
VISITORS' ADDRESSES, SHORTENED (0.1.59). One definition of the shortening, used by every place that writes an address:
the ordinary gateway log rows and console lines (transform/address-minimise-log), the audit records
(transform/address-minimise-audit), and the tenant shipper.

THE RULE FOR ONE ADDRESS. An address that is internal (config.addressMinimisation.internalRanges) stays whole. A public IPv4
address becomes its network (203.0.113.0/24), a public IPv6 address its network (2001:db8:1::/48); an IPv4-mapped IPv6 address
(::ffff:a.b.c.d) counts as IPv4. A port and the brackets round an IPv6 address are dropped, a zone id is cut. An address that
cannot be shortened with CERTAINTY is replaced as a whole, never let through: by 0.0.0.0/0 when it looks like IPv4 and by ::/0
for the rest. The meaning of those two: an address was here that could not be shortened with certainty.

HOW, WITH WHAT OTTL HAS (v0.158.0: IsInCIDR, replace_pattern, IsMatch; nothing parses an address or computes a network).
The statements are written so that a statement that fails (error_mode: ignore skips it, and whatever was there stays) can only
leave the PLACEHOLDER behind, never the original:
  1. the result starts as the placeholder, set first and unconditionally;
  2. the cleaned text is rewritten, in place, only by a statement that says "this is a well-formed internal address" (IsInCIDR,
     guarded by a strict pattern: "@@" in front of it) or "this has exactly this shape" (one regular expression per shape: "@@" and the
     network). "@@" cannot start a shape, so a rewritten value is not rewritten again; a raw "@" is turned into "#" first, so
     no input can pass for a marked value; only a value that starts with "@@" is copied into the result;
  3. the original value is deleted unconditionally afterwards, in a statement that cannot fail, and the result is written back.
The IPv6 shapes are enumerated, because "::" stands for ONE OR MORE zero groups and the first n groups (n = prefix / 16) of an
address are known only when the zero run covers every position up to n. With b groups before "::" and a after it, b + a <= 7:
  b < n  needs a <= 8 - n   (n = 3: "1::2:3:4:5:6:7" has ONE zero group and starts 1:0:2, so it is not 1::/48: placeholder);
  b >= n always: the first n groups are written out.
Spellings outside the enumerated shapes (an IPv4 tail after the groups, a mapped address written in hex) get the placeholder.
Upper case is lower-cased first.

Lists (source_ips, claimed_addresses, source_xff) are unrolled to 8 entries: no alpha function and no feature gate. Entries past the 8th are
replaced by ONE placeholder entry, and the last entry (the peer) is always kept and shortened on its own.
*/}}

{{/* A strict IPv4 octet, and the whole address. Leading zeros are refused (ambiguous: octal). */}}
{{- define "otel-collector-daemonset.addr.v4" -}}
^(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])(?:[.](?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])){3}$
{{- end }}

{{/*
The IPv6 shapes for a prefix of .n groups (16 bits each), as a JSON list of {re, grp}: re is the pattern WITHOUT anchors and
with the kept groups captured as group 1 (grp true) or no group (grp false: the kept groups are all zero); the network is
"<group 1>::/<16 n>" or "::/<16 n>". Lower case only.
*/}}
{{- define "otel-collector-daemonset.addr.v6cases" -}}
{{- $n := .n | int }}
{{- $H := "[0-9a-f]{1,4}" }}
{{- $cases := list }}
{{- /* eight groups, no "::" */}}
{{- $cases = append $cases (dict "re" (printf "(%s(?::%s){%d})(?::%s){%d}" $H $H (sub $n 1) $H (sub 8 $n)) "grp" true) }}
{{- /* b < n groups before "::", at most 8 - n after it */}}
{{- $after := printf "(?:%s(?::%s){0,%d})?" $H $H (sub 7 $n) }}
{{- range $b := until $n }}
  {{- if eq $b 0 }}
    {{- $cases = append $cases (dict "re" (printf "::%s" $after) "grp" false) }}
  {{- else }}
    {{- $cases = append $cases (dict "re" (printf "(%s(?::%s){%d})::%s" $H $H (sub $b 1) $after) "grp" true) }}
  {{- end }}
{{- end }}
{{- /* b >= n groups before "::": the first n are written out; at most 7 - b after it */}}
{{- range $b := untilStep $n 8 1 }}
  {{- $tail := "" }}
  {{- if lt $b 7 }}{{ $tail = printf "(?:%s(?::%s){0,%d})?" $H $H (sub 6 $b) }}{{ end }}
  {{- $cases = append $cases (dict "re" (printf "(%s(?::%s){%d})(?::%s){%d}::%s" $H $H (sub $n 1) $H (sub $b $n) $tail) "grp" true) }}
{{- end }}
{{- toJson $cases }}
{{- end }}

{{/*
The v4 shape for a prefix of 8, 16 or 24 bits: {re, to} with the kept octets as group 1, anchored.
*/}}
{{- define "otel-collector-daemonset.addr.v4net" -}}
{{- $p := .p | int }}
{{- if eq $p 24 }}{{ dict "re" "^([0-9]+[.][0-9]+[.][0-9]+)[.][0-9]+$" "to" "$$1.0/24" | toJson }}
{{- else if eq $p 16 }}{{ dict "re" "^([0-9]+[.][0-9]+)[.][0-9]+[.][0-9]+$" "to" "$$1.0.0/16" | toJson }}
{{- else if eq $p 8 }}{{ dict "re" "^([0-9]+)(?:[.][0-9]+){3}$" "to" "$$1.0.0.0/8" | toJson }}
{{- else }}{{ fail (printf "config.addressMinimisation.ipv4Prefix is %d: 8, 16 or 24 (a prefix that is not on an octet boundary needs arithmetic OTTL does not have)." $p) }}
{{- end }}
{{- end }}

{{/*
THE STATEMENTS FOR ONE ADDRESS VALUE. Arguments: k (a unique key prefix for this value in `cache`), in (an OTTL getter of the
raw value), w (an OTTL condition that says the value is there), internal (list of CIDR strings), ipv4Prefix, ipv6Prefix.
The result is left in cache["<k>o"]; a JSON list of statements.
*/}}
{{- define "otel-collector-daemonset.addr.entry" -}}
{{- $k := .k }}
{{- $T := printf "cache[\"%st\"]" $k }}
{{- $O := printf "cache[\"%so\"]" $k }}
{{- $w := printf "(%s)" .w }}
{{- $has := printf "%s != nil" $T }}
{{- $v4 := include "otel-collector-daemonset.addr.v4" . }}
{{- $lb := "\\\\x5b" }}
{{- $rb := "\\\\x5d" }}
{{- /* THE WORKING VALUE is the cleaned text itself, in cache[<k>t]. A shape that matches rewrites it to "@@" and the network (or, for an internal
       address, "@@" in front of the whole address); "@@" cannot start a shape, so a later shape cannot match it again, which is what the
       "first match wins" flag used to do. The long condition is tested once, in the first two statements; the rest test only that the working
       value is there. Only a value that starts with "@@" is copied into the result at the end. */}}
{{- $s := list }}
{{- $s = append $s (printf "set(%s, String(%s)) where %s" $T .in $w) }}
{{- $s = append $s (printf "set(%s, \"::/0\") where %s" $O $w) }}
{{- $s = append $s (printf "set(%s, \"0.0.0.0/0\") where %s and IsMatch(%s, \"^[0-9.]+(?::[0-9]+)?$\")" $O $has $T) }}
{{- /* a raw "@" would pass for our marker: the value that has one matches no shape, so it ends as the placeholder, as before */}}
{{- $s = append $s (printf "replace_pattern(%s, \"@\", \"#\") where %s" $T $has) }}
{{- /* clean: [v6]:port, [v6], v4:port, a zone id, upper case, the mapped form */}}
{{- $s = append $s (printf "replace_pattern(%s, \"^%s([0-9a-fA-F:.]*)%s:[0-9]+$\", \"$$1\") where %s" $T $lb $rb $has) }}
{{- $s = append $s (printf "replace_pattern(%s, \"^%s([0-9a-fA-F:.]*)%s$\", \"$$1\") where %s" $T $lb $rb $has) }}
{{- $s = append $s (printf "replace_pattern(%s, \"^([0-9.]+):[0-9]+$\", \"$$1\") where %s" $T $has) }}
{{- $s = append $s (print "replace_pattern(" $T ", \"%[^%]*$\", \"\") where " $has) }}
{{- $s = append $s (printf "set(%s, ToLowerCase(%s)) where %s" $T $T $has) }}
{{- $s = append $s (printf "replace_pattern(%s, \"^::ffff:([0-9.]+)$\", \"$$1\") where %s" $T $has) }}
{{- /* internal: whole. The result is set from the checked value itself (never through the marker), and only then is the working value marked, so
       that no shape can touch it; a forged "@@" in the input cannot make an address pass as internal. */}}
{{- if .internal }}
  {{- $list := toJson .internal }}
  {{- $s = append $s (printf "set(%s, %s) where %s and IsMatch(%s, \"%s\") and IsInCIDR(%s, %s)" $O $T $has $T $v4 $T $list) }}
  {{- $s = append $s (printf "set(%s, %s) where %s and IsMatch(%s, \"^[0-9a-f]*:[0-9a-f:]*$\") and Len(%s) <= 39 and IsInCIDR(%s, %s)" $O $T $has $T $T $T $list) }}
  {{- $s = append $s (printf "set(%s, Concat([\"@@\", %s], \"\")) where %s and %s == %s" $T $T $has $O $T) }}
{{- end }}
{{- /* public IPv4: its network, in one statement (the strict octets, the kept ones captured) */}}
{{- $o := "(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])" }}
{{- $p4 := .ipv4Prefix | int }}
{{- if eq $p4 24 }}{{ $s = append $s (printf "replace_pattern(%s, \"^(%s[.]%s[.]%s)[.]%s$\", \"@@$$1.0/24\") where %s" $T $o $o $o $o $has) }}
{{- else if eq $p4 16 }}{{ $s = append $s (printf "replace_pattern(%s, \"^(%s[.]%s)[.]%s[.]%s$\", \"@@$$1.0.0/16\") where %s" $T $o $o $o $o $has) }}
{{- else if eq $p4 8 }}{{ $s = append $s (printf "replace_pattern(%s, \"^(%s)[.]%s[.]%s[.]%s$\", \"@@$$1.0.0.0/8\") where %s" $T $o $o $o $o $has) }}
{{- else }}{{ fail (printf "config.addressMinimisation.ipv4Prefix is %d: 8, 16 or 24 (a prefix that is not on an octet boundary needs arithmetic OTTL does not have)." $p4) }}
{{- end }}
{{- /* public IPv6: its network, one shape at a time, one statement each */}}
{{- $p6 := .ipv6Prefix | int }}
{{- if or (lt $p6 16) (gt $p6 64) (ne (mod $p6 16) 0) }}{{ fail (printf "config.addressMinimisation.ipv6Prefix is %d: 16, 32, 48 or 64." $p6) }}{{ end }}
{{- $n6 := div $p6 16 }}
{{- range $cs := include "otel-collector-daemonset.addr.v6cases" (dict "n" $n6) | fromYamlArray }}
  {{- $to := printf "@@::/%d" $p6 }}
  {{- if $cs.grp }}{{ $to = printf "@@$$1::/%d" $p6 }}{{ end }}
  {{- $s = append $s (printf "replace_pattern(%s, \"^%s$\", \"%s\") where %s" $T $cs.re $to $has) }}
{{- end }}
{{- /* the result: only a value that a shape marked */}}
{{- /* the result of a shape: the marker AND the form of a network at the configured length (an address that is not whole), nothing else */}}
{{- $s = append $s (printf "set(%s, %s) where %s and IsMatch(%s, \"^@@(?:[0-9.]+/%d|[0-9a-f:]*::/%d)$\")" $O $T $has $T $p4 $p6) }}
{{- $s = append $s (printf "replace_pattern(%s, \"^@@\", \"\") where %s != nil" $O $O) }}
{{- toJson $s }}
{{- end }}

{{/*
INTERNAL RANGES AS REGULAR EXPRESSIONS, for FREE TEXT only (a console line or an error line cannot call IsInCIDR per match).
Arguments: ranges (list of CIDR strings). Returns {v4, v6}: alternations (possibly empty strings). IPv4: any prefix length,
the partial octet enumerated. IPv6: ::1/128, and prefixes of 16 bits or fewer whose first group is four hex digits (fc00::/7,
fe80::/10, fd00::/8 ...). A range that is not one of those is NOT an error: in free text its addresses are simply shortened
too (the safe side); the attribute fields use IsInCIDR and honour every range.
*/}}
{{- define "otel-collector-daemonset.addr.textInternal" -}}
{{- $v4 := list }}
{{- $v6 := list }}
{{- range $r := .ranges }}
  {{- $parts := splitList "/" $r }}
  {{- if eq (len $parts) 2 }}
  {{- $addr := index $parts 0 }}
  {{- $p := index $parts 1 | int }}
  {{- if contains ":" $addr }}
    {{- if and (eq $addr "::1") (eq $p 128) }}{{ $v6 = append $v6 "::1" }}{{ end }}
    {{- $first := index (splitList ":" $addr) 0 }}
    {{- if and $first (le $p 16) (ge $p 1) (eq (len $first) 4) }}
      {{- $h := int (printf "0x%s" $first) }}
      {{- $n := 1 }}
      {{- range $i := until (int (sub 16 $p)) }}{{ $n = mul $n 2 }}{{ end }}
      {{- $lo := mul (div $h $n) $n }}
      {{- if ge $lo 4096 }}
        {{- $alts := list }}
        {{- range $i := until (int $n) }}{{ $alts = append $alts (printf "%04x" (add $lo $i)) }}{{ end }}
        {{- $v6 = append $v6 (printf "(?:%s)[0-9a-fA-F:.]*" (join "|" $alts)) }}
      {{- end }}
    {{- end }}
  {{- else }}
    {{- $o := splitList "." $addr }}
    {{- if and (eq (len $o) 4) (ge $p 0) (le $p 32) }}
      {{- $fixed := div $p 8 }}
      {{- $rem := mod $p 8 }}
      {{- $pieces := list }}
      {{- range $i, $oct := $o }}
        {{- if lt $i $fixed }}{{ $pieces = append $pieces (printf "%d" ($oct | int)) }}
        {{- else if and (eq $i $fixed) (gt $rem 0) }}
          {{- $n := 1 }}
          {{- range $j := until (int (sub 8 $rem)) }}{{ $n = mul $n 2 }}{{ end }}
          {{- $lo := mul (div ($oct | int) $n) $n }}
          {{- $alts := list }}
          {{- range $j := until (int $n) }}{{ $alts = append $alts (printf "%d" (add $lo $j)) }}{{ end }}
          {{- $pieces = append $pieces (printf "(?:%s)" (join "|" $alts)) }}
        {{- else }}{{ $pieces = append $pieces "(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])" }}
        {{- end }}
      {{- end }}
      {{- $v4 = append $v4 (join "[.]" $pieces) }}
    {{- end }}
  {{- end }}
  {{- end }}
{{- end }}
{{- dict "v4" (join "|" $v4) "v6" (join "|" $v6) | toJson }}
{{- end }}

{{/*
THE ATTRIBUTE FIELDS, in two statement groups that each stand alone (a group has its own `cache` use: nothing is read from another
group): scalarStatements, the keys .keys that are each a whole address, and xffStatements, `source_xff` as a comma list unrolled to
8 entries. .extra is an OTTL condition followed by " and " (or empty) that every statement also needs (the span kind, for traces).
*/}}
{{- define "otel-collector-daemonset.addr.scalarStatements" -}}
{{- $cfg := .cfg }}
{{- $extra := .extra | default "" }}
{{- $internal := $cfg.internalRanges | default list }}
{{- $s := list }}
{{- range $i, $f := without .keys "source_xff" }}
  {{- $w := printf "%sattributes[\"%s\"] != nil" $extra $f }}
  {{- $s = concat $s (include "otel-collector-daemonset.addr.entry" (dict "k" (printf "f%d" $i) "in" (printf "attributes[\"%s\"]" $f) "w" $w "internal" $internal "ipv4Prefix" $cfg.ipv4Prefix "ipv6Prefix" $cfg.ipv6Prefix) | fromYamlArray) }}
  {{- $s = append $s (printf "delete_key(attributes, \"%s\") where %s" $f $w) }}
  {{- $s = append $s (printf "set(attributes[\"%s\"], cache[\"f%do\"]) where cache[\"f%do\"] != nil" $f $i $i) }}
{{- end }}
{{- toJson $s }}
{{- end }}

{{- define "otel-collector-daemonset.addr.xffStatements" -}}
{{- $cfg := .cfg }}
{{- $extra := .extra | default "" }}
{{- $internal := $cfg.internalRanges | default list }}
{{- $s := list }}
{{- $xw := printf "%sattributes[\"source_xff\"] != nil" $extra }}
{{- $s = append $s (printf "set(cache[\"xx\"], String(attributes[\"source_xff\"])) where %s" $xw) }}
{{- $s = append $s "replace_pattern(cache[\"xx\"], \"\\\\s+\", \"\") where cache[\"xx\"] != nil" }}
{{- $s = append $s "set(cache[\"xs\"], Split(cache[\"xx\"], \",\")) where cache[\"xx\"] != nil" }}
{{- $s = append $s "set(cache[\"xacc\"], \"\") where cache[\"xx\"] != nil" }}
{{- range $i := until 8 }}
  {{- $w := printf "cache[\"xs\"] != nil and Len(cache[\"xs\"]) > %d" $i }}
  {{- $s = concat $s (include "otel-collector-daemonset.addr.entry" (dict "k" (printf "x%d" $i) "in" (printf "cache[\"xs\"][%d]" $i) "w" $w "internal" $internal "ipv4Prefix" $cfg.ipv4Prefix "ipv6Prefix" $cfg.ipv6Prefix) | fromYamlArray) }}
  {{- $s = append $s (printf "set(cache[\"xacc\"], Concat([cache[\"xacc\"], \",\", cache[\"x%do\"]], \"\")) where %s" $i $w) }}
{{- end }}
{{- /* more than 8 entries: ONE placeholder for the ones in the middle, and the last entry on its own */}}
{{- $s = append $s "set(cache[\"xacc\"], Concat([cache[\"xacc\"], \",::/0\"], \"\")) where cache[\"xs\"] != nil and Len(cache[\"xs\"]) > 8" }}
{{- $s = append $s "set(cache[\"xlast\"], ExtractPatterns(cache[\"xx\"], \",(?P<v>[^,]*)$\")) where cache[\"xs\"] != nil and Len(cache[\"xs\"]) > 8" }}
{{- $lw := "cache[\"xlast\"] != nil" }}
{{- $s = concat $s (include "otel-collector-daemonset.addr.entry" (dict "k" "xl" "in" "cache[\"xlast\"][\"v\"]" "w" $lw "internal" $internal "ipv4Prefix" $cfg.ipv4Prefix "ipv6Prefix" $cfg.ipv6Prefix) | fromYamlArray) }}
{{- $s = append $s (printf "set(cache[\"xacc\"], Concat([cache[\"xacc\"], \",\", cache[\"xlo\"]], \"\")) where %s" $lw) }}
{{- $s = append $s "replace_pattern(cache[\"xacc\"], \"^,\", \"\") where cache[\"xacc\"] != nil" }}
{{- $s = append $s (printf "delete_key(attributes, \"source_xff\") where %s" $xw) }}
{{- $s = append $s "set(attributes[\"source_xff\"], cache[\"xacc\"]) where cache[\"xacc\"] != nil" }}
{{- toJson $s }}
{{- end }}

{{/* The condition of a group: any of the keys is on the item (evaluated ONCE per item, before the group runs). */}}
{{- define "otel-collector-daemonset.addr.anyOf" -}}
{{- $c := list }}
{{- range .keys }}{{ $c = append $c (printf "attributes[\"%s\"] != nil" .) }}{{ end }}
{{- printf "%s(%s)" (.extra | default "") (join " or " $c) }}
{{- end }}

{{/*
THE ORDINARY LOG ROWS (transform/address-minimise-log, and the tenant shipper): STATEMENT GROUPS, each with a `conditions` entry that
the transform processor evaluates ONCE per record and that skips the whole group when false, so a line that carries no address costs
a few checks and nothing more (measured: tests/address-shortening-cost-docker.py). Every group stands alone (what one writes to `cache`
no other reads). Three groups:
  1. the attribute fields client.address, src.addr, raw_peer_address, verified_client_address (each a whole address), when any is set;
  2. source_xff (a comma list, unrolled to 8), when it is set;
  3. the free text (a console or error line carrying `src.addr=<address>[:port]` or `"src.addr":"<address>"`, also client.address; the
     port is dropped as well), when the body holds the key. The two keys are searched as plain lower-case text (no case folding, so the
     search is a substring search): the proxy writes them in lower case.
Free text works by MARKERS: an address that is already handled gets `@@` right after its key, so a later rule that starts at the key and
wants a digit or a bracket does not see it; the last rule turns anything still unmarked into `::/0`; the markers are removed at the end.
A port follows an IPv6 address only inside brackets ([2001:db8::7]:443); an unbracketed IPv6 address has none, so `::1:2` is an
address, not `::1` and a port. Arguments: cfg (the addressMinimisation values). Returns the list of groups.
*/}}
{{- define "otel-collector-daemonset.addr.textStatements" -}}
{{- $cfg := .cfg }}
{{- $internal := $cfg.internalRanges | default list }}
{{- $s := list }}
{{- $q := "\\\\x22" }}
{{- $sp := "\\\\s" }}
{{- $lb := "\\\\x5b" }}
{{- $rb := "\\\\x5d" }}
{{- $tk := include "otel-collector-daemonset.addr.textKeyList" $cfg | fromJsonArray }}
{{- $alts := list }}
{{- range $k := $tk }}
  {{- if not (regexMatch "^[A-Za-z0-9._-]+$" (toString $k)) }}{{ fail (printf "config.addressMinimisation.textKeys: %q is not a key (letters, digits, dot, underscore and hyphen only)." (toString $k)) }}{{ end }}
  {{- $alts = append $alts (replace "." "[.]" $k) }}
{{- end }}
{{- /* the key must start at a boundary (so myipAddress= is not ipAddress=), and is followed by =address, ="address" or ":"address" */}}
{{- $bs := "\\\\x5c" }}
{{- /* a quote may carry a backslash before it: the line of one program logged inside the JSON string of another (\"src.addr\":\"203.0.113.9\") */}}
{{- $key := printf "((?:^|[^A-Za-z0-9_.\\\\x2d])(?:%s)(?:=%s?%s?|%s?%s%s*:%s*%s?%s))" (join "|" $alts) $bs $q $bs $q $sp $sp $bs $q }}
{{- $ti := include "otel-collector-daemonset.addr.textInternal" (dict "ranges" $internal) | fromYaml }}
{{- $bound := "([^0-9a-fA-F:.]|$)" }}
{{- if $ti.v4 }}
  {{- $s = append $s (printf "replace_pattern(body.string, \"(?i)%s(%s?)(%s)((?::[0-9]+)?)%s\", \"$$1@@$$2$$3$$4$$5\")" $key $lb $ti.v4 $bound) }}
{{- end }}
{{- if $ti.v6 }}
  {{- $s = append $s (printf "replace_pattern(body.string, \"(?i)%s(%s(?:%s)%s(?::[0-9]+)?|(?:%s))%s\", \"$$1@@$$2$$3\")" $key $lb $ti.v6 $rb $ti.v6 $bound) }}
{{- end }}
{{- /* public IPv4 in text: its network, the port dropped; the address must end at a boundary (203.0.113.9:abc is not an address plus a port) */}}
{{- $p4 := $cfg.ipv4Prefix | int }}
{{- /* a STRICT octet (0-255, no leading zero), like addr.v4: 999.1.1.1 and 010.1.1.1 are not addresses and fall to the last rule */}}
{{- $o3 := "(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])" }}
{{- if eq $p4 24 }}{{ $s = append $s (printf "replace_pattern(body.string, \"(?i)%s(%s[.]%s[.]%s)[.]%s(?::[0-9]+)?%s\", \"$$1@@$$2.0/24$$3\")" $key $o3 $o3 $o3 $o3 $bound) }}
{{- else if eq $p4 16 }}{{ $s = append $s (printf "replace_pattern(body.string, \"(?i)%s(%s[.]%s)[.]%s[.]%s(?::[0-9]+)?%s\", \"$$1@@$$2.0.0/16$$3\")" $key $o3 $o3 $o3 $o3 $bound) }}
{{- else if eq $p4 8 }}{{ $s = append $s (printf "replace_pattern(body.string, \"(?i)%s(%s)[.]%s[.]%s[.]%s(?::[0-9]+)?%s\", \"$$1@@$$2.0.0.0/8$$3\")" $key $o3 $o3 $o3 $o3 $bound) }}
{{- else }}{{ fail (printf "config.addressMinimisation.ipv4Prefix is %d: 8, 16 or 24." $p4) }}
{{- end }}
{{- /* public IPv6: bracketed (with an optional port) or not (no port); both brackets or none */}}
{{- $p6 := $cfg.ipv6Prefix | int }}
{{- range $cs := include "otel-collector-daemonset.addr.v6cases" (dict "n" (div $p6 16)) | fromYamlArray }}
  {{- if $cs.grp }}
    {{- $s = append $s (printf "replace_pattern(body.string, \"(?i)%s(?:%s%s%s(?::[0-9]+)?|%s)%s\", \"$$1@@$$2$$3::/%d$$4\")" $key $lb $cs.re $rb $cs.re $bound $p6) }}
  {{- else }}
    {{- $s = append $s (printf "replace_pattern(body.string, \"(?i)%s(?:%s%s%s(?::[0-9]+)?|%s)%s\", \"$$1@@::/%d$$2\")" $key $lb $cs.re $rb $cs.re $bound $p6) }}
  {{- end }}
{{- end }}
{{- $s = append $s (printf "replace_pattern(body.string, \"(?i)%s[^@%s,;)%s%s\\\\x27][^%s,;)%s%s\\\\x27]*\", \"$$1@@::/0\")" $key $sp $q $bs $sp $q $bs) }}
{{- $s = append $s "replace_pattern(body.string, \"@@\", \"\")" }}
{{- toJson $s }}
{{- end }}

{{/*
THE KEYS OF THE FREE-TEXT RULE (0.1.68), one definition for the text statements and for the conditions that select them. The keys the chart
always applies (src.addr, client.address, raw_peer_address: the keys the gateway writes the peer's address under) plus
addressMinimisation.textKeys, each once. A list set in values replaces the DEFAULT list, so it can only ADD keys; it cannot take a mandatory key
away. `source_xff` is never applied here, whatever the list holds: the console line's source_xff is masked whole by the shared `transform`
(which runs first), and an address rule that read the masked value would turn it into the placeholder. Argument: cfg (the addressMinimisation values).
Returns a JSON list.
*/}}
{{- define "otel-collector-daemonset.addr.textKeyList" -}}
{{- $keys := list "src.addr" "client.address" "raw_peer_address" }}
{{- range $k := (.textKeys | default list) }}{{ $keys = append $keys (toString $k) }}{{ end }}
{{- without (uniq $keys) "source_xff" | toJson }}
{{- end }}

{{- define "otel-collector-daemonset.addr.logGroups" -}}
{{- $cfg := .cfg }}
{{- $keys := list "client.address" "src.addr" "raw_peer_address" "verified_client_address" }}
{{- $groups := list }}
{{- $groups = append $groups (dict "context" "log" "conditions" (list (include "otel-collector-daemonset.addr.anyOf" (dict "keys" $keys "extra" ""))) "statements" (include "otel-collector-daemonset.addr.scalarStatements" (dict "cfg" $cfg "keys" $keys "extra" "") | fromYamlArray)) }}
{{- $groups = append $groups (dict "context" "log" "conditions" (list "attributes[\"source_xff\"] != nil") "statements" (include "otel-collector-daemonset.addr.xffStatements" (dict "cfg" $cfg "extra" "") | fromYamlArray)) }}
{{- $tk := include "otel-collector-daemonset.addr.textKeyList" $cfg | fromJsonArray }}
{{- $conds := list }}
{{- range $k := $tk }}
  {{- if not (regexMatch "^[A-Za-z0-9._-]+$" (toString $k)) }}{{ fail (printf "config.addressMinimisation.textKeys: %q is not a key (letters, digits, dot, underscore and hyphen only)." (toString $k)) }}{{ end }}
  {{- $conds = append $conds (printf "IsMatch(body.string, \"%s\")" (replace "." "\\\\." $k)) }}
{{- end }}
{{- if $conds }}
{{- $groups = append $groups (dict "context" "log" "conditions" $conds "statements" (include "otel-collector-daemonset.addr.textStatements" (dict "cfg" $cfg) | fromYamlArray)) }}
{{- end }}
{{- toJson $groups }}
{{- end }}

{{/*
THE STATEMENTS OF THE AUDIT RECORDS (transform/address-minimise-audit), run AFTER the projection (so the action and the outcome
are known) and before batch, in logs/audit and logs/gateway-audit, from this one definition, so the two cannot drift apart; the
export copy is an exporter of those pipelines and so gets the shortened record.
An EXACT address stays (krateo.request.client_address and the entries of source_ips and claimed_addresses) only for three conditions, nothing else:
krateo.audit.outcome = denied; krateo.action in audit.exactAddress.actions (exact names); an entry of
audit.exactAddress.resources (api group, resource, subresource, namespace, verbs) that the record matches, never on a dry run. Every other record loses krateo.request.client_address (removed, not shortened) and has
the public entries of both lists written as a network (internal ones whole). A statement that fails leaves
`exact` unset, which is the closed side.
krateo.request.claimed_addresses (0.1.77): the addresses named by a request's headers, a field of their own beside source_ips. Shortened by the same
statements under the same conditions (addr.listStatements). A record may hold 32 entries: 8, a placeholder and the last one are kept here too, so a long list
stays visible as a long one, and no entry is kept as it came. Every entry more would cost 27 statements, in the config and on every audit record. Here the last entry is not the peer.
source_ips: the last entry is the peer.
*/}}
{{/* A name as the text of an OTTL string literal that is a regular expression matching exactly that name: the metacharacters quoted, then the backslash and the double quote escaped for the literal. */}}
{{- define "otel-collector-daemonset.addr.lit" -}}
{{- . | toString | regexQuoteMeta | replace "\\" "\\\\" | replace "\"" "\\\"" -}}
{{- end }}

{{/*
ONE LIST OF ADDRESSES OF AN AUDIT RECORD. Arguments: cfg, field (the attribute), k (the prefix of its names in `cache`, different for every list of
the group), acc (the name in `cache` under which the new list grows, different too). The first 8 entries one by one; with more than 8, one placeholder for
the middle ones and the last entry on its own, found with ExtractPatterns on the list's JSON text. The attribute is deleted unconditionally (of a record that is
not exact) before the new list is written, so a statement that fails leaves a placeholder or nothing, never an entry as it came.
Names in `cache`: <k>0t, <k>0o ... <k>7t, <k>7o, <k>last, <k>lt, <k>lo.
*/}}
{{- define "otel-collector-daemonset.addr.listStatements" -}}
{{- $cfg := .cfg }}
{{- $k := .k }}
{{- $F := printf "attributes[\"%s\"]" .field }}
{{- $A := printf "cache[\"%s\"]" .acc }}
{{- $L := printf "cache[\"%slast\"]" $k }}
{{- $internal := $cfg.internalRanges | default list }}
{{- $s := list }}
{{- $base := printf "cache[\"exact\"] == nil and %s != nil" $F }}
{{- range $i := until 8 }}
  {{- $w := printf "%s and Len(%s) > %d" $base $F $i }}
  {{- $s = concat $s (include "otel-collector-daemonset.addr.entry" (dict "k" (printf "%s%d" $k $i) "in" (printf "%s[%d]" $F $i) "w" $w "internal" $internal "ipv4Prefix" $cfg.ipv4Prefix "ipv6Prefix" $cfg.ipv6Prefix) | fromYamlArray) }}
  {{- $s = append $s (printf "append(%s, cache[\"%s%do\"]) where %s" $A $k $i $w) }}
{{- end }}
{{- $big := printf "%s and Len(%s) > 8" $base $F }}
{{- $s = append $s (printf "append(%s, \"::/0\") where %s" $A $big) }}
{{- $s = append $s (printf "set(%s, ExtractPatterns(String(%s), \",\\\\x22(?P<v>[^\\\\x22]*)\\\\x22\\\\x5d$\")) where %s" $L $F $big) }}
{{- $s = concat $s (include "otel-collector-daemonset.addr.entry" (dict "k" (printf "%sl" $k) "in" (printf "%s[\"v\"]" $L) "w" (printf "%s != nil" $L) "internal" $internal "ipv4Prefix" $cfg.ipv4Prefix "ipv6Prefix" $cfg.ipv6Prefix) | fromYamlArray) }}
{{- $s = append $s (printf "append(%s, cache[\"%slo\"]) where %s != nil" $A $k $L) }}
{{- $s = append $s (printf "delete_key(attributes, \"%s\") where %s" .field $base) }}
{{- $s = append $s (printf "set(%s, %s) where cache[\"exact\"] == nil and %s != nil" $F $A $A) }}
{{- toJson $s }}
{{- end }}

{{- define "otel-collector-daemonset.addr.auditStatements" -}}
{{- $cfg := .cfg }}
{{- $audit := $cfg.audit | default dict }}
{{- $exact := $audit.exactAddress | default dict }}
{{- $s := list }}
{{- /* 1. a refusal. krateo.audit.outcome ONLY: the old field `outcome` is not read. */}}
{{- $s = append $s "set(cache[\"exact\"], true) where attributes[\"krateo.audit.outcome\"] == \"denied\"" }}
{{- /* 2. an action of the list, by its exact name (no prefix matching: a new action errs on the side of less data) */}}
{{- $acts := list }}
{{- range $a := ($exact.actions | default list) }}
  {{- if or (contains "*" $a) (eq $a "") }}{{ fail (printf "config.addressMinimisation.audit.exactAddress.actions: %q is not an exact action name." $a) }}{{ end }}
  {{- $acts = append $acts (include "otel-collector-daemonset.addr.lit" $a) }}
{{- end }}
{{- /* one statement for all the names: an exact, anchored match (the attribute is read as text, so a missing or non-text value matches no name) */}}
{{- if $acts }}
  {{- $s = append $s (printf "set(cache[\"exact\"], true) where IsMatch(String(attributes[\"krateo.action\"]), \"^(?:%s)$\")" (join "|" $acts)) }}
{{- end }}
{{- /* 3. an entry of resources: group, resource, subresource (optional), verbs. A dry run never counts. */}}
{{- $g := "attributes[\"krateo.audit.object_ref.api_group\"]" }}
{{- $sub := "attributes[\"krateo.audit.object_ref.subresource\"]" }}
{{- range $e := ($exact.resources | default list) }}
  {{- if or (not $e.resource) (contains "*" $e.resource) (contains "*" ($e.group | default "")) (contains "*" ($e.subresource | default "")) }}
    {{- fail (printf "config.addressMinimisation.audit.exactAddress.resources: entry %s needs a resource and no wildcard." (toJson $e)) }}
  {{- end }}
  {{- if not $e.verbs }}{{ fail (printf "config.addressMinimisation.audit.exactAddress.resources: entry %s has no verbs; an entry without verbs would release every request on the resource." (toJson $e)) }}{{ end }}
  {{- $gc := printf "%s == %s" $g (toJson $e.group) }}
  {{- if not $e.group }}{{ $gc = printf "(%s == nil or %s == \"\")" $g $g }}{{ end }}
  {{- if and $e.namespace (or (contains "*" (toString $e.namespace)) (not (regexMatch "^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$" (toString $e.namespace)))) }}
    {{- fail (printf "config.addressMinimisation.audit.exactAddress.resources: entry %s: namespace is an exact name, no wildcard." (toJson $e)) }}
  {{- end }}
  {{- $nc := "" }}
  {{- if $e.namespace }}{{ $nc = printf " and attributes[\"k8s.namespace.name\"] == %s" (toJson $e.namespace) }}{{ end }}
  {{- $sc := printf "(%s == nil or %s == \"\")" $sub $sub }}
  {{- if $e.subresource }}{{ $sc = printf "%s == %s" $sub (toJson $e.subresource) }}{{ end }}
  {{- $vs := list }}
  {{- range $v := $e.verbs }}
    {{- if or (contains "*" $v) (eq $v "") }}{{ fail (printf "config.addressMinimisation.audit.exactAddress.resources: verb %q is not an exact verb." $v) }}{{ end }}
    {{- $vs = append $vs (include "otel-collector-daemonset.addr.lit" $v) }}
  {{- end }}
  {{- /* one statement per entry; the verbs are an exact, anchored alternation on the attribute read as text */}}
  {{- $s = append $s (printf "set(cache[\"exact\"], true) where IsMatch(String(attributes[\"krateo.audit.verb\"]), \"^(?:%s)$\") and attributes[\"krateo.audit.object_ref.resource\"] == %s and %s and %s%s and attributes[\"krateo.audit.dry_run\"] != true and attributes[\"krateo.audit.dry_run\"] != \"true\"" (join "|" $vs) (toJson $e.resource) $gc $sc $nc) }}
{{- end }}
{{- $s = append $s "delete_key(attributes, \"krateo.request.client_address\") where cache[\"exact\"] == nil" }}
{{- $s = concat $s (include "otel-collector-daemonset.addr.listStatements" (dict "cfg" $cfg "field" "krateo.request.source_ips" "k" "s" "acc" "nips") | fromYamlArray) }}
{{- /* A text in the place of the list names no entry: it becomes a list of one placeholder before the list statements read it. */}}
{{- $s = append $s "set(attributes[\"krateo.request.claimed_addresses\"], Split(\"::/0\", \",\")) where cache[\"exact\"] == nil and attributes[\"krateo.request.claimed_addresses\"] != nil and not IsList(attributes[\"krateo.request.claimed_addresses\"])" }}
{{- $s = concat $s (include "otel-collector-daemonset.addr.listStatements" (dict "cfg" $cfg "field" "krateo.request.claimed_addresses" "k" "c" "acc" "nclaimed") | fromYamlArray) }}
{{- toJson $s }}
{{- end }}

{{/*
THE STATEMENTS OF THE TRACES (transform/address-minimise-trace): the tracing library sets client.address on every server span from
the FIRST X-Forwarded-For value, so a visitor's address would stand in otel_traces. The keys in addressMinimisation.traces.keys
(client.address, network.peer.address, source.address, http.client_ip, net.peer.ip, net.sock.peer.addr, src.addr, source_xff) are
shortened on span attributes, resource attributes and span event attributes. No exact exception: exact addresses exist only in the
audit trail. On a span only when its kind is SERVER or CONSUMER, or it is a gateway span (a `gateway` attribute): the peer keys of a
CLIENT span name the server that was called, and shortening them would lose the destination for nothing. Resource and event
attributes are shortened whatever the span.
*/}}
{{- define "otel-collector-daemonset.addr.traceStatements" -}}
{{- $cfg := .cfg }}
{{- $keys := (($cfg.traces | default dict).keys | default list) }}
{{- $scalars := without $keys "source_xff" }}
{{- $kind := "(kind == SPAN_KIND_SERVER or kind == SPAN_KIND_CONSUMER or attributes[\"gateway\"] != nil) and " }}
{{- $groups := list }}
{{- range $ctx := list (dict "c" "span" "extra" $kind) (dict "c" "resource" "extra" "") (dict "c" "spanevent" "extra" "") }}
  {{- if $scalars }}
    {{- $groups = append $groups (dict "context" $ctx.c "conditions" (list (include "otel-collector-daemonset.addr.anyOf" (dict "keys" $scalars "extra" $ctx.extra))) "statements" (include "otel-collector-daemonset.addr.scalarStatements" (dict "cfg" $cfg "keys" $scalars "extra" "") | fromYamlArray)) }}
  {{- end }}
  {{- if has "source_xff" $keys }}
    {{- $groups = append $groups (dict "context" $ctx.c "conditions" (list (include "otel-collector-daemonset.addr.anyOf" (dict "keys" (list "source_xff") "extra" $ctx.extra))) "statements" (include "otel-collector-daemonset.addr.xffStatements" (dict "cfg" $cfg "extra" "") | fromYamlArray)) }}
  {{- end }}
{{- end }}
{{- toJson $groups }}
{{- end }}

{{/*
ADDRESS MINIMISATION IN THE COLLECTOR CONFIG (config.addressMinimisation, this chart's own key, read and removed in
collectorConfig). Adds the processor transform/address-minimise-log while `enabled` (the ordinary rows and lines of the
gateway), and the audit processor while `audit.enabled`. error_mode ignore, on purpose: the statements are written so that a
skipped statement leaves the placeholder, never the original (see the header of this file).
*/}}
{{- define "otel-collector-daemonset.withAddressMinimisation" -}}
{{- $cfg := .config | fromYaml }}
{{- if hasKey $cfg "Error" }}{{ fail "address minimisation: opentelemetry-collector.config is not valid YAML" }}{{ end }}
{{- $am := .am }}
{{- $processors := $cfg.processors | default dict }}
{{- if $am.enabled }}
{{- $_ := set $processors "transform/address-minimise-log" (dict "error_mode" "ignore" "log_statements" (include "otel-collector-daemonset.addr.logGroups" (dict "cfg" $am) | fromYamlArray)) }}
{{- end }}
{{- if (($am.traces) | default dict).enabled }}
{{- $_ := set $processors "transform/address-minimise-trace" (dict "error_mode" "ignore" "trace_statements" (include "otel-collector-daemonset.addr.traceStatements" (dict "cfg" $am) | fromYamlArray)) }}
{{- end }}
{{- if (($am.audit) | default dict).enabled }}
{{- $astmts := include "otel-collector-daemonset.addr.auditStatements" (dict "cfg" $am) | fromYamlArray }}
{{- $_ := set $processors "transform/address-minimise-audit" (dict "error_mode" "ignore" "log_statements" (list (dict "context" "log" "conditions" (list "attributes[\"krateo.request.client_address\"] != nil or attributes[\"krateo.request.source_ips\"] != nil or attributes[\"krateo.request.claimed_addresses\"] != nil") "statements" $astmts))) }}
{{- end }}
{{- $_ := set $cfg "processors" $processors }}
{{- /* Wiring: right after `transform` (the masking every log pipeline here runs), in the pipelines that carry the gateway's ordinary
       rows and the console lines of every pod: logs (filelog) and logs/gateway (the OTLP access-log record). Never in the audit
       pipelines (they have their own, below) and never before an exporter that is not behind it: a debug exporter, if one is ever
       configured, is an exporter of a pipeline and so runs after every processor of that pipeline. */}}
{{- $pipelines := $cfg.service.pipelines | default dict }}
{{- if $am.enabled }}
{{- range $name := list "logs" "logs/gateway" "logs/otlp-pods" "logs/otlp-sources" }}
  {{- if hasKey $pipelines $name }}
  {{- $p := index $pipelines $name }}
  {{- $new := list }}
  {{- range $x := ($p.processors | default list) }}
    {{- $new = append $new $x }}
    {{- if eq $x "transform" }}{{ $new = append $new "transform/address-minimise-log" }}{{ end }}
  {{- end }}
  {{- $_ := set $p "processors" $new }}
  {{- end }}
{{- end }}
{{- end }}
{{- if (($am.traces) | default dict).enabled }}
{{- range $name := list "traces" }}
  {{- if hasKey $pipelines $name }}
  {{- $p := index $pipelines $name }}
  {{- $new := list }}
  {{- range $x := ($p.processors | default list) }}
    {{- $new = append $new $x }}
    {{- if eq $x "transform" }}{{ $new = append $new "transform/address-minimise-trace" }}{{ end }}
  {{- end }}
  {{- $_ := set $p "processors" $new }}
  {{- end }}
{{- end }}
{{- end }}
{{- if (($am.audit) | default dict).enabled }}
{{- range $name := list "logs/audit" "logs/gateway-audit" }}
  {{- if hasKey $pipelines $name }}
  {{- $p := index $pipelines $name }}
  {{- $new := list }}
  {{- $placed := false }}
  {{- range $x := ($p.processors | default list) }}
    {{- if eq $x "batch" }}{{ $new = append $new "transform/address-minimise-audit" }}{{ $placed = true }}{{ end }}
    {{- $new = append $new $x }}
  {{- end }}
  {{- /* No batch processor in front of the ClickHouse exporter any more (the exporter batches): the statements run last. */}}
  {{- if not $placed }}{{ $new = append $new "transform/address-minimise-audit" }}{{ end }}
  {{- $_ := set $p "processors" $new }}
  {{- end }}
{{- end }}
{{- end }}
{{- toYaml $cfg }}
{{- end }}
