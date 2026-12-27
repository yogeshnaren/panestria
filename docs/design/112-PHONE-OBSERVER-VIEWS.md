# Private phone observer views

This AOS-028-S5 component reuses Mission Control's canonical metadata projections,
pending plan/action inbox, task timeline and PUBLIC Build evidence reader. The
private ingress supplies a fixed root descriptor and an authenticated capability;
the client requires agreement. Neither is an authorization grant: the closed
phone boundary and canonical device role still enforce every request.

An optional `build_evidence_store` selects an existing owner-private directory.
The phone opens it read-only and rechecks protected bytes/current scoped PUBLIC
policy. It creates no store and exposes no raw artifact/diff/profile route.
Selecting a store changes the phone profile digest and requires a new pairing;
omitting it preserves the preceding profile identity. An unconfigured reader
stays explicitly unconfirmed rather than inventing checks or a release pass.

Freshness uses browser monotonic elapsed time; server observation timestamps
remain human-readable last-seen labels. Old activity/timeline metadata is labeled
unconfirmed after failed reads; failed or aged evidence/inbox rows are hidden.
Phone background/page-return and device offline/online events clear the view and
require canonical revalidation. Network/visibility hints cannot advance status.
Revocation clears authenticated views and last-seen labels on the next denied
read. There is no background push, service worker, persistent browser data store,
offline task execution or remote decision UI. Existing desktop/storage clocks and
mutation modes retain their separate behavior.

Validation must connect production assets, actual CLI/TLS/PG/cookies, protected
Build publication and a 390px touch viewport. Terminate/restart the disposable
listener, interrupt the emulated device, and revoke its canonical session. Native
provider/auth/capacity and visibility are explicit fixtures. Browser emulation
with a temporary self-signed certificate is not actual phone/private-network
qualification; TC08 and complete S4-S6/G3 remain open. No owner ingress, database,
certificate trust, services or network configuration is changed by these checks.

## The agents' work (2026-12-26)

With `"agents": true` in `phone.json`, the address of the phone's server opens the page of the agents
instead: the same list, the same work and the same exact question as on the laptop, made by the same
code. `/#more` still opens the views above. What the server allows is in
[design 127](127-AGENT-THREADS.md#the-phone-only-reads). What the page keeps:

- It has no button and no field that would start, answer or change something. One line says that this is
  done on the computer. A question has its text and the time that is left, but no "Allow this".
- The page and the server have to agree that this phone may see the work. If they do not, the page
  shows nothing and asks to be loaded again.
- A page that goes to the background, or a phone without a connection, shows nothing. When it comes
  back, it reads again and opens the same work, but not at the same line.
- What the computer has not confirmed goes away after about 20 seconds, and the page says that the
  computer does not answer, or that it is busy.
- It keeps nothing on the phone except the cookie of its session, which lasts for one hour. For the
  phone's own "back", the browser also remembers that something was open, but not what.
- The times are those of the computer. The clock of the phone may be wrong, and may be set back while the
  computer is silent: old work goes away all the same.
- Only a code that the server has refused is called wrong. In every other case it stays, so that it can
  be sent again. The page names its commands as they work with an installed Panestria, in the
  folder with the phone's file.
- It does not show which AIs are ready, nor what each one said last: the phone's server does not know it.

The tests are in `apps/mission-control/tests/agents-page.mjs` (a made-up server that is late, refuses or
goes away) and `tests/integration/test_phone_agents_page.py` (the real command, TLS, a database and a
small window with touch). Not tried: a real phone, a real private network, real agents.
