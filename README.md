# Rainforest EAGLE Local

A local-only Home Assistant custom integration for Rainforest Automation EAGLE gateways, with EAGLE 3 HTTPS support. It talks directly to `/cgi-bin/post_manager` on your LAN and does not use Rainforest, Rainge, or any other cloud service.

## Installation

### HACS

1. In HACS, open **Integrations**, choose the menu, then **Custom repositories**.
2. Add this repository URL as an **Integration** repository.
3. Install **Rainforest EAGLE Local** and restart Home Assistant.
4. Go to **Settings → Devices & services → Add integration** and select **Rainforest EAGLE Local**.

### Manual fallback

Copy `custom_components/rainforest_eagle_local` into the `custom_components` directory under your Home Assistant configuration directory, restart Home Assistant, and add the integration from **Settings → Devices & services**.

## Configuration

You need the EAGLE's host/IP, Cloud ID (username), and Install Code (password). Defaults are tailored to current EAGLE 3 firmware:

- Protocol: HTTPS
- Verify SSL certificate: off (the gateway commonly has a self-signed/local certificate)
- Polling interval: 10 seconds (minimum 5 seconds)

Protocol, verification, and interval can be changed later with **Configure**. Credentials remain in the Home Assistant config entry and are never logged. The integration supports Home Assistant reauthentication when the EAGLE rejects saved credentials.

## Entities

The integration issues one `device_query` with `<All>Y</All>` per polling cycle. It exposes:

- instantaneous demand/current power;
- nonnegative grid import and export power derived from signed current power;
- separate delivered/imported and received/exported cumulative energy;
- connection status and last contact;
- voltage, current, frequency, price, and rate label when the meter reports those variables.

Power and energy values use the units returned by the EAGLE API. The documented meter response returns formatted values such as `21.499 kW`; the integration does not reapply Zigbee multiplier/divisor values. Import and export are deliberately never combined into an ambiguous net-energy total.

**Current power** remains the signed net grid reading. **Grid import power** is its
positive part, and **Grid export power** is the magnitude of its negative part;
both are nonnegative kW sensors and one reads zero when power flows in the other
direction. Use those two power sensors with Energy Compositor's grid import and
export power channels. Keep **Energy imported** and **Energy exported** as the
corresponding cumulative energy sources.

The stock Home Assistant integration's principal EAGLE-200 behavior is preserved: meter discovery, current demand, delivered energy, received energy, local polling, stable hardware-address IDs, and device metadata. This custom integration adds explicit HTTPS/certificate options, more precise setup errors, reauthentication, diagnostics, and additional optional variables.

## Troubleshooting

- A timeout using HTTP with an EAGLE 3 usually means the protocol should be HTTPS.
- Leave certificate verification disabled for the EAGLE's self-signed certificate. Enable it only if your device presents a certificate trusted by Home Assistant.
- `Invalid authentication` means either the Cloud ID or Install Code was rejected.
- `Invalid response` means the endpoint answered but did not return the expected EAGLE XML or no `electric_meter` was listed.
- Confirm that Home Assistant can route to the EAGLE IP and that TCP port 443 (HTTPS) or 80 (HTTP) is reachable.

Diagnostics redact the Install Code and Cloud ID and contain no authorization header.

## Communication and recovery

Normal polling remains one `device_query` per configured interval (10 seconds by
default). Setup uses one `device_list` followed by the first `device_query`;
credential validation uses one `device_list`. Options changes reload the entry;
manual entity refreshes use Home Assistant's coordinator and its debouncer.
There is no cloud access, background retry loop, or immediate request retry.

The API uses Home Assistant's shared aiohttp session and connection pool. Complete
successful responses return connections to that pool, allowing HTTPS keepalive
without a new TCP connection or TLS handshake for every poll when the gateway
supports it. The integration never closes the shared session. Unload cancels and
awaits this client's active request; Home Assistant stops the coordinator's
scheduled work. Reload creates a new client using the same managed session.

All commands, including setup and configuration probes, share a guard for the
same normalized host on the HA event loop. An overlapping caller fails promptly
instead of queuing another request. Use the same host spelling throughout:
different DNS aliases or an IP address and hostname cannot be recognized as the
same physical gateway by this guard. Other integrations and diagnostic tools
also remain outside the guard.

Requests retain the 15-second overall deadline, including headers and body, and
now explicitly bound connection/pool acquisition and TCP/TLS establishment to
10 seconds and response reads to 15 seconds (all within the overall deadline).
Responses are streamed with a 1 MiB limit enforced during download. Exceptions,
timeouts, and cancellations release or close the response. Redirects are reported
as unexpected HTTP statuses rather than issuing additional requests. Existing
HTTP/HTTPS and certificate verification choices are unchanged.

After failed updates the coordinator uses exponential backoff with jitter:
for failure number `n`, the ceiling is `min(300, configured_interval * 2**n)`
seconds; the next interval is randomly selected between half that ceiling
(at least the configured interval) and the ceiling. At the default interval the
successive ranges are 10–20, 20–40, 40–80, 80–160, then 150–300 seconds.
HA's timer rounding permits a retry up to one second early. Manual refreshes
respect this cooldown and do not build a request backlog or postpone the
scheduled retry. Successful communication immediately restores the configured
interval. Recovery is detected at the next retry, potentially about five minutes
after a gateway recovers during a sustained outage. Initial setup failures use
HA's own setup retry lifecycle. HTTP 401/403 starts HA reauthentication rather
than transient backoff.

Coordinator failures make entities unavailable using HA's usual availability
handling. Missing, nonnumeric, nonfinite, negative cumulative energy, or
incompatible-unit numeric measurements are unavailable rather than replaced by
zero. Valid readings retain their existing IDs, units, signed power split, and
`total_increasing` energy semantics. Missing optional variables do not invalidate
other readings. An explicitly disconnected meter or an empty reading set fails
the update. Last successful data may remain in diagnostics during an outage;
it is not published as an available current measurement.

HA logs the initial failure and recovery state transitions; repeated failure
details and request timings are debug only. Integration diagnostics include
consecutive failed updates, seconds since the last successful update, current
retry interval and remaining cooldown, current and previous outage duration,
request duration, and transport/update error categories. Outage duration starts
when the first failed update completes. Authentication stops polling under HA's
reauthentication lifecycle and is identified separately from transient failures.

Error categories distinguish DNS resolution, TCP establishment, TLS/certificate
errors, connection timeouts, HTTP response/read timeouts, overall deadlines,
unexpected statuses, invalid XML or payloads, and missing/disconnected meter
data. A connection timeout covers pool acquisition, TCP establishment **or a
TLS handshake**: aiohttp cannot reliably separate these without additional
transport tracing. A response timeout may occur while waiting for headers or
body data. Numeric validity is reflected by individual sensor availability.

## Networking review findings

The original code already reused HA's managed session, consumed successful
response bodies inside context managers, performed sequential discovery and
initial refresh, and used one all-variable query per normal poll. No session
leak, normal polling overlap, or causal link to an EAGLE firmware failure was
established. This change preserves those efficient aspects.

Confirmed gaps were the absence of a cross-client request guard, unchanged poll
frequency throughout an outage, authentication failures treated as ordinary
polling failures, undifferentiated connection errors, response-size validation
only after downloading the entire body, and acceptance of invalid numeric
sensor values. These have been addressed with targeted transport, coordinator,
and availability changes.

Repeated failed connections or simultaneous configuration and polling requests
could plausibly pressure an embedded HTTPS service. That remains a hypothesis,
not evidence that this integration stalled the EAGLE. Healthy request frequency
and connection reuse are fundamentally unchanged; failure request frequency is
reduced, overlapping requests are prevented for the same configured host, and
resource cleanup is explicit. Firmware may close idle connections, so the exact
number of connections and handshakes must be measured on the device.

An embedded gateway may also keep returning cached meter values while its meter
link is stalled. The integration rejects explicit disconnection but cannot infer
freshness from identical readings or assume a universal `LastContact` age limit
across firmware. Inspect connection status and raw `LastContact` in diagnostics
when investigating that separate failure mode.

Implementation follows the [HA coordinated polling and availability guidance](https://contributors.home-assistant.io/core/integrations/fetching-data/),
[HA shared-session helper](https://github.com/home-assistant/core/blob/dev/homeassistant/helpers/aiohttp_client.py),
and [aiohttp pooling and timeout documentation](https://docs.aiohttp.org/en/stable/client_reference.html).

## Automated validation

Run the repository checks from a development environment with pytest,
pytest-asyncio, aiohttp, and ruff installed:

```sh
python -m pytest -q
python -m ruff check .
python -m ruff format --check .
python -m compileall -q custom_components tests
git diff --check
```

The tests use mocked networking and controlled monotonic time for transport
failure categories (including simulated TLS connection and HTTP read timeouts),
backoff, manual refresh cooldown, recovery, response limits, cancellation,
unload, and sensor semantics. A loopback aiohttp HTTP server additionally proves
connection reuse over repeated requests and client replacement. It does not
prove EAGLE HTTPS keepalive behavior. No hardware or real-time sleeps are needed.
The HA policy tests use explicit test doubles; they do not validate HA's actual
scheduler, reauthentication engine, or registry. Full integration validation
requires a supported Home Assistant installation with Python 3.13 or newer as
appropriate for that HA release. The repository has no existing CI workflow.

## Physical EAGLE-3 validation

1. Record firmware and HA versions, configured interval, existing entity IDs,
   energy statistics, and baseline request/handshake counts. Install this version
   and reload the integration while keeping the same entry and transport options.
2. Verify signed power and import/export direction at the configured interval,
   unchanged cumulative energy and IDs, and optional sensors. Capture traffic
   passively for several minutes: expect one query per interval and persistent
   TCP/TLS connections when the gateway allows them. Avoid extra active probes
   during this baseline.
3. Temporarily block HA-to-gateway traffic using a reversible network rule.
   Confirm entities become unavailable, diagnostics show the outage/category,
   retry intervals grow within the documented ranges, and normal logs do not
   repeat per request. Trigger several manual refreshes and confirm they do not
   bypass cooldown. Remove the block and verify automatic recovery on the next
   attempt, a recovery log, normal polling, and continuous energy totals.
4. Reload/unload during a request and restore the entry. Confirm requests stop
   when unloaded, resume after setup, and no unclosed-session warnings appear.
   Optionally test rejected credentials on a test entry, then restore them via
   HA reauthentication; verify no repeated transient retry loop.
5. Run unattended for several days and compare outage frequency, request timing,
   TCP connection count, and TLS handshakes with the baseline. A passing short
   test does not establish that a firmware stall has been fixed.

If HTTPS stalls again, collect diagnostics and timestamps before power-cycling.
Compare TCP port reachability, HTTP port 80, utility meter/cloud operation, and
a separately bounded TLS handshake probe. A successful TCP connection followed
by a stalled ClientHello, especially with working cloud/meter links, is useful
evidence for Rainforest support. Include firmware, uptime, passive packet traces,
and whether other LAN clients can complete TLS. Redact credentials and meter
identifiers before sharing traces. Backoff reduces pressure but cannot restart
a stuck HTTPS service; power-cycling may still be necessary.

## API scope and known limitations

Implemented commands are `device_list` and `device_query`; the transport exposes a generic `async_command()` for future commands. `device_details`, device control, smart plugs, thermostats, historical/uploader data, and cloud APIs are not currently exposed. The first attached `electric_meter` is used. Optional sensors remain unavailable when the meter does not publish their corresponding variable.

The Rainforest local API documentation is available from the [Rainforest developer resources](https://www.rainforestautomation.com/support/developer/).

