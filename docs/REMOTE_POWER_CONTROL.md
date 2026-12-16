# Remote Power Control

The power-control APIs are disabled until root-owned wrappers are installed.
The application never runs `systemctl` or SSH directly.

## API

`POST /api/v1/system/power/{target}` is exposed by AGX for `raspberry`, `nx`,
and `agx`. Requests require this body:

```json
{"confirm":"SHUTDOWN","reason":"end of operation","force":false}
```

AGX forwards Raspberry and NX requests to the NX internal endpoint. NX only
accepts `raspberry` and `nx` targets. Raspberry health is checked first; an
unreachable Raspberry is not scheduled unless `force` is true.

The endpoints return `202` after a wrapper has accepted the request. They do
not prove that power has already been removed.

## Privileged Wrappers

Install root-owned, non-writable wrappers before enabling the API:

```text
/usr/local/sbin/agx-poweroff
/usr/local/sbin/nx-poweroff
/usr/local/sbin/nx-rpi-poweroff
```

Each wrapper must use `systemd-run --on-active=<delay>` to schedule the actual
poweroff after its HTTP response is delivered. The Raspberry wrapper uses a
dedicated NX SSH key with `StrictHostKeyChecking=yes` and a forced command on
the Raspberry. Do not reuse the operator key or embed a password.

Grant only those wrapper paths through sudoers. Do not grant `systemctl` or
`NOPASSWD: ALL` to AGX or NX service users.

## Rollout

1. Install wrappers and restricted sudoers entries.
2. Restart AGX and NX gateways.
3. Validate requests with an incorrect and correct `confirm` token.
4. Validate each target manually: Raspberry first, NX second, AGX last.

AGX is a shared host. Its target powers off the entire host, including
containers unrelated to the train stack.
