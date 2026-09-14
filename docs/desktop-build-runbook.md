# Familiar Studio desktop release gates

## Server admission ceilings

The server loads one immutable `admission_limits` snapshot when creating the
application. An absent section uses provider ceiling 1 and host ceiling 4.
An explicitly configured section must supply both positive integer defaults;
null, boolean, zero, negative and unknown settings refuse startup.

```yaml
admission_limits:
  default_provider_limit: 1
  default_host_limit: 4
  provider_accounts:
    provider:example: 2
```

Account keys come from the server-loaded worker specification, using the same
resolver as project governance. Client account/family values cannot create a
new quota bucket. An unknown worker or missing specification refuses admission.
The authorized actor supplies the host identity; missing identity refuses
admission. A host declaration or project request can tighten the applicable
server ceiling. Reservations remain durable across server restarts.

Change these settings in the operator-controlled server config, then restart
under the exclusive live lock. No credentials belong in this section. Verify
concurrent admission refusals before increasing limits. This document records
source behavior; signing, package and live results require separate receipts.
