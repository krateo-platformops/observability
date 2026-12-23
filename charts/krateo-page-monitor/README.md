# krateo-page-monitor

An **openly declared monitoring user**. It signs in to a portal through the normal sign-in page and, at an interval,
opens a list of the portal's pages with a real browser, **read only**, so that the portal's own response-time
measurement (the browser span `krateo.page.ready`) has data even when no person is using it.

Nothing in the chart names a portal, a page, an account or a customer: you give it the portal's address, the pages and a
Secret with the monitoring user's name and password. It is not a load generator and not a scraper: one browser, one page
at a time, a few pages every ten minutes.

## Install

Create a Secret with the monitoring user's credentials (an account that exists on the portal, with read access only):

```sh
kubectl -n monitoring create secret generic page-monitor-signin \
  --from-literal=username=<monitoring user> --from-literal=password=<password>
```

```yaml
# values.yaml
portalUrl: https://portal.example.com
pages:
  - path: /dashboard
  - path: /compositions
    stay: 5
signIn:
  existingSecret:
    name: page-monitor-signin
```

```sh
helm install page-monitor oci://ghcr.io/krateo-platformops/charts/krateo-page-monitor -f values.yaml
```

Three values have no default and the render is refused, with a text that says which, while one is missing: `portalUrl`,
`pages` (at least one) and `signIn.existingSecret.name`. A path must begin with a single `/` (a path on the portal's own
origin); anything else is refused.

## What it runs

One Deployment, **one replica, strategy Recreate**, and not a CronJob: the browser stays open, so one session is reused
until it ends. That is one sign-in per session, not one per round.

The pod has two containers of the **same** image (no image of our own): `browser`, the image's own **chromedriver started alone**
on `localhost:4444` (the Selenium Grid and its Java process, which the image starts by default, are not run: less memory, a faster
start, and nothing between the script and the driver that could log what is typed; the driver's log is off), and `monitor`, which runs the script of this chart's ConfigMap (`files/monitor.py`,
Python standard library only, WebDriver over HTTP) on the image's own `python3`. The image is pinned by tag and digest.

## A round

Every `intervalSeconds` (default 600, at least 60) a round opens each page in `pages`, in order:

1. a **full load** (the driver's URL command), never a change inside the page;
2. waits until the page is **ready**: the `ready.busySelector` element is gone, AND (if set) the `ready.readySelector`
   element exists, AND the page has **no open data request** (fetch or XMLHttpRequest, counted from the call until the answer's headers are
   there or it fails, so a stream that never ends does not block) AND requested no new resource for `ready.quietSeconds` (2)
   (from `performance.getEntriesByType('resource')`, which lists only finished requests: hence the counter of open ones).
   The counter is a small script the browser runs before the page's own scripts (`Page.addScriptToEvaluateOnNewDocument`); it
   changes neither the arguments nor the results of those calls. If the browser refuses it, the rule is the resource timing alone
   and one `krateo.page.monitor.session` line says `open_request_counter_unavailable`. A page that is not ready after `ready.timeoutSeconds` (20) is a `timeout`;
3. stays `staySeconds` (2; a page may set its own `stay`) more, then opens the next page.

`durationMs` is the time until the page was ready **without the quiet wait** (the later of the moment everything else held and
the moment of its last resource), so that it compares with the portal's own measurement. A page that answers 200 with an error
shown inside a single-page application is **not noticed**, unless `ready.errorSelector` names the element that shows it
(then the result is `error`, detail `error_selector`).

**The portal may say itself when it is ready.** `ready.userTimingMark` names a User Timing mark
(`performance.mark(name, {detail: {outcome: "ready", errored: 0}})`). As soon as a mark of that name exists on the page load, the
page is ready (no quiet wait); with a mark named, a page that never sets it is a `timeout` (there is no fallback: it would quietly measure something else), so name a mark only when the portal's version sets it. A `detail.outcome` other than `ready` makes the result `error` with detail `outcome_<text>`; a
numeric `detail.errored` is written into the page's line as `portalErrored`.

**Failed data requests.** The same script counts the answers of status 400 or more on the portal's own origin (optionally only
paths holding `ready.failedRequestPath`) and writes `failedRequests` (a number) and `failedByStatus` (for example
`{"404": 2}`, never an address) into the page's line. The page stays `ready`: it is information, not a verdict.

**Selectors** (`ready.*`, `signIn.startSelector`, `signIn.selectors.*`) are CSS, or XPath when they start with `xpath=`
(for example `xpath=//button[normalize-space()='Sign in with SSO']`, for a button that can only be told by its visible name).
`browserLanguage` (default `en-US`) is the browser's `--lang` and Accept-Language.

At the end of the round it waits `endWaitSeconds` (10) on the last page, so the browser sends its telemetry, and then opens
a blank page. **Leaving a page early makes the portal's own measurement count it as abandoned and falsifies the
measurement**; that is why the monitor never moves on before the page is ready and has stayed. A round never overlaps with
the next: when one ran longer than the interval, the next starts right after it.

Only full loads of the configured pages are measured. The monitor does not click through the portal.

## Signing in

Only through the portal's **own sign-in page**: when the portal sends the browser to `signIn.path` (default `/login`) the
monitor signs in, with `signIn.selectors` (defaults: `input[autocomplete="username"]`, `input[type="password"]`,
`[type="submit"]`; set them for a form that differs), and loads the page again. It signs in again only when the session ended;
if the browser is sent to the sign-in page right after a sign-in, the page is a `signed_out` result and nothing more is tried
in that visit.

**The form may be on an identity provider on another origin.** Set `signIn.startSelector` to the button on the portal's
sign-in page that leads to the provider (single sign-on): it is the second and last thing this program ever clicks (the
first is the form's own button). The form may take the user name on one page and the password on the next; both are handled.
When the portal's session has ended but the provider still knows the person, the button alone brings the browser back and
nothing is typed. Without `startSelector` the form is on the portal itself.

**Where it may type.** `signIn.formOrigin` (default: the portal's own origin) is the ONLY origin at which the user name and the
password may be typed. The browser's URL is compared with it, scheme, host and port exactly, **directly before each of the
two fields** is typed; anything else is not typed and the result is `unexpected_origin` (a look-alike form at another address
gets nothing). During a sign-in the browser may be on the portal and on that origin and nowhere else; afterwards only on the
portal. The test serves the same form from a third address, and runs a mutant of the script without the comparisons, which
must type the password there, to prove it can see the difference.

**Both on one page.** If `formOrigin` is not the portal's own, fields on the portal's sign-in page are ignored, always: there only
`startSelector` counts. After the provider the browser may be on the sign-in path again while the portal exchanges the code
(`/login?code=...`); that only means "wait", until it is left or `signIn.timeoutSeconds` is over. When the portal returns
to **another** path for the code exchange (for example `/auth?code=...`), set `signIn.callbackPath`: while the browser is
there the monitor waits (it does not count as signed in), and if it is still there when `signIn.timeoutSeconds` is over the
sign-in fails with the reason `callback_not_completed`. Without it, the sign-in counts once the browser has settled on the portal.

**Slow forms and short errors.** A form on the portal itself that submits by script keeps its fields visible for a moment:
"rejected" is decided only when the same fields are still there 5 s after the submit, and "needs attention" only after 5 s on
the same address. Driver errors that are only a page changing under the script (a stale element, an element that cannot be
clicked yet) do not fail the sign-in; the loop goes on until its time limit, and what was submitted is not submitted twice.
When the element is looked up first, the origin is compared after the lookup and typing goes to THAT element: if the page changed
in between, the driver answers "stale element reference" and nothing is typed.

**A sign-in that is not kept.** If the sign-in page comes again right after a sign-in went through, that is a failed sign-in
with its waits (`reason: session_not_kept`); the failures are reset only when a page of the portal has loaded after a sign-in.

**An extra page after the sign-in** (terms, a new password, a second factor) is never filled in: the result is
`sign_in_needs_attention` with that page's path and nothing of its content, and it counts as a failed sign-in.

The user name and the password come from the Secret, **mounted as files** and read at each sign-in. They are never in an
environment variable, an argument, a log line or an error text; the test searches the container logs, every process's command
line and environment, `docker inspect` and the OTLP output for the password.

**After a failed sign-in** it waits `signIn.backoffMinutes` (default 5 and 15 minutes) before the next try, one wait after each
failure; after the last wait it makes one final try (three attempts in all). Then `signIn.retryAfterMinutes` (default 60)
applies: **one further try every that many minutes, without end**, never more than one per round, and the result says
`slow_retry` (the first time with `attempts`, `last` and `waitMinutes`); the round's line carries `signIn: slow_retry`, so that
"waiting for a sign-in" is told from "the page is broken" (`waiting` is one of the first waits, `ok` a working session). This is
for an account whose password renews itself and whose identity provider follows the Secret some minutes later: stopping for good
after the third failure would end the measurement. A **changed Secret is tried at once**, whatever the wait. `0` keeps the
stricter behaviour: after the third failure it **stops until the Secret changes** (`signIn: stopped`). The value is 0 or at least
15 (the render is refused below that). While it waits, a round opens no page and reports every page as `signed_out`.

**Compare it with the provider's lock limits** before you shorten anything: the number of wrong attempts that locks an account
(often 5 to 10, in some providers 30), the window in which they are counted, and how long the lock lasts. Within that window
this monitor adds `1 + len(backoffMinutes)` attempts at once and then one per `retryAfterMinutes`, so over a window of W minutes
about `1 + len(backoffMinutes) + W / retryAfterMinutes`. With the defaults that is 3 attempts in the first 20 minutes and one
more each hour; a provider that counts failures for 12 hours sees up to 15 of them. If that is above the threshold, raise
`retryAfterMinutes`, use fewer `backoffMinutes`, or set 0 and let the Secret's change be the only trigger.

## Read only

It never clicks anything but the sign-in button, on the sign-in page, and submits no other form: every request it makes is a
GET, except that one sign-in POST. It only opens configured paths. If the browser ends up on **another origin** the page is an
`error` (`other_origin`) and is not counted. The account should have read access only; the chart cannot make that so.

## Its own result

One JSON line per page, per round and per sign-in event, on the `monitor` container's log:

```json
{"event":"krateo.page.monitor.page","time":"...","round":"1766400000-a1b2c3","path":"/dashboard","result":"ready","durationMs":2610}
{"event":"krateo.page.monitor.round","time":"...","round":"1766400000-a1b2c3","pages":2,"ready":2,"failed":0,"durationMs":19800,"signIn":"ok"}
```

`result` is `ready`, `timeout`, `error` (with `detail`: a status such as `http_500`, `other_origin` or a driver error code),
`signed_out`, `unexpected_origin` or `sign_in_needs_attention` (the last two only for a refused sign-in; its own line carries
the path). `durationMs` runs from the start of the load that counted to the moment the page was ready, quiet period
included; it is this monitor's own figure, not the portal's span. Container logs are not collected everywhere, so the same
lines can also be exported as **OTLP logs over HTTP**: set `otlp.endpoint` (for example `http://collector:4318`; `/v1/logs`
is added) and `otlp.serviceName`.

### Alert (optional, off)

`alerting.enabled: true` renders one `Alert` (the kind from alert-provider-crd; install after it): **no fully ready round in
`alerting.missedRounds` (3) intervals**, which also fires when no round ran at all. It reads the round line, so it needs the
container logs or the OTLP export in the log store.

## Security

* **Restricted pod**: non-root (uid 1200, the image's user), no privilege escalation, all capabilities dropped, seccomp
  `RuntimeDefault`; the script container's root filesystem is read only. The browser's own filesystem is not (the image
  writes its home and a temporary profile), `/dev/shm` is a memory volume (`shm.sizeLimit`).
* **Chromium runs with `--no-sandbox`.** Its sandbox needs privileges (user namespaces or `CAP_SYS_ADMIN`) that a restricted
  pod does not have. This is acceptable here because the browser only opens the configured portal's pages, as a read only
  user, never a link it is given; and the pod has **no service account token** (`automountServiceAccountToken: false`, no
  role) and no ingress, so a compromised browser reaches nothing of the cluster's API.
* **NetworkPolicy** (default on): egress to DNS, to the **portal's port**, to the form origin's port when it differs, and when
  `otlp.endpoint` is set to its port; nothing else, and no ingress. A NetworkPolicy cannot follow a host name, so the rule is
  **by port, to any address**; name the addresses in `networkPolicy.portalCidrs`, `formOriginCidrs` and `otlpCidrs` to narrow it.
  Without `portalCidrs` the pod can reach any address on the portal's port. The browser is started with `--disable-component-update`
  and `--safebrowsing-disable-auto-update` (and the driver adds `--disable-background-networking`), so it does not contact the
  browser maker's update or Safe Browsing servers on its own; set `portalCidrs` so that the policy, not only the switches, holds.
* The user agent carries `userAgentSuffix` (default `KrateoPageMonitor/<chart version>`) where the browser allows it (best effort), and the account is a
  declared monitoring user: tell the portal's operator.

## Resources

Requests add up to **0.4 CPU and about 1 GiB** (browser 300m and 832Mi, script 100m and 192Mi). Limits are 2 CPUs and 1536Mi
for the browser and 200m and 256Mi for the script (`resources.browser`, `resources.monitor`): a throttled Chromium makes the
portal look slow, and the response time is the purpose. The script does **not** report CPU throttling per page: it would need
the browser container's `cpu.stat`, and a container sees only its own cgroup, not its sibling's. Watch the browser container's
`container_cpu_cfs_throttled_*` metrics from the node instead.

## Values

See `values.yaml`, which is commented, and `values.schema.json` (closed, every key described).

## Tests

`hack/check-page-monitor-render.py` (what is refused, what the pod looks like) and `tests/page-monitor-docker.py` (the
rendered pod's two containers, the real image, against a fake portal: a sign-in form, content that arrives late, a page that
never finishes, a page that answers 500, a session that ends in the middle of a round, a wrong password, buttons and forms as
traps, an identity provider on another origin with a two-step form, an extra page after the sign-in, a look-alike form at a
third address, and a search for the password) run in `.github/workflows/check-browser-resource.yaml`.
