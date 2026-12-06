"""Level-3 ACL cases for zenohd.json5 (run by check.sh --acl).

Every session reaches zenohd through the HAProxy front end, which is what
decides the role: it verifies the client's chain against the mesh ROOT and
then sends a `tool-` CN (on the operator allowlist) to zenohd's unix
socket and a `kd240-` CN to its loopback tcp listener. zenohd's ACL reads
only the link protocol, so the subject a session matches is the listener
it arrived on.

Sessions: two devices (kd240-t1, node ids a1 and a2), a tool (tool-t1), a
browser (ws, no cert), and an observer (`kd240-observer`) that may subscribe
to and receive app/** -- two rules check.sh adds to a copy of the ACL for
the test alone. A put the ACL wrongly lets in therefore reaches the
observer; without it, a denied put would have nobody permitted to receive
it and the case could not fail. The observer's CN is board-shaped because
the front end admits only kd240-* and allowlisted tool-* CNs, and it gets
those two rules through the same `tcp` subject every board matches -- which
costs the cases nothing, since a denied put is denied at *ingress* and so
never enters the router for an egress rule to leak. The devices
are either clients of the front end (--devices client) or clients of a
second zenohd that links to it router-to-router with kd240-t1's chain
(--devices router, the KD240's way).

Identity model: there are no certificates here at all. A board is any
session on the tcp listener and an operator any session on the unix
socket, so the two roles no longer overlap -- a `tool-` certificate used
to match the CN-less `kd240` subject as well and silently inherit the
board rules, including a put on app/proc/*/state. It does not any more,
and the `4 tool put app/proc/x/state stopped` case is where that shows.

What used to be the "unlisted" cases -- a certificate from the right CA
whose CN is in no list -- is not an ACL question any more: the front end
refuses it outright rather than demoting it to a board. check.sh's level 2
covers that, along with the other four refusals.

Each device declares, like middleware's responder, both the bare key and
the per-node key `@mw/node/<id>/<key>`. A query's outcome is the set of
successful replies, error replies and whether only Zenoh's own timeout
came back.
"""

import argparse
import json
import sys
import time

import zenoh

A1 = "00000000000000a1"
A2 = "00000000000000a2"
TIMEOUT = 2.0


def session(endpoint, certs=None, cn=None, root=None):
    """A client session. With a CN it presents that holder's chain (its own
    certificate then the issuing CA) and trusts `root` alone, which is what
    an enrolled board or tool is given."""
    conf = {
        "mode": "client",
        "connect": {"endpoints": [endpoint]},
        "scouting": {"multicast": {"enabled": False}, "gossip": {"enabled": False}},
    }
    if cn:
        conf["transport"] = {"link": {"tls": {
            "root_ca_certificate": root,
            "connect_certificate": f"{certs}/{cn}.chain",
            "connect_private_key": f"{certs}/{cn}.key",
            "enable_mtls": True,
        }}}
    return zenoh.open(zenoh.Config.from_json5(json.dumps(conf)))


# What a tool and the browser may query, written out here (not read from
# the config) so that a typo in a config key fails its case. The keys are
# middleware's (mw-stack src/loader.rs, posix-node, mwctl).
TOOL_KEYS = [
    "sys/info", "sys/board", "sys/manifest", "sys/manifest/cm", "sys/peers", "sys/trust/info",
    "sys/payload/status", "sys/payload/binding",
    "sys/loader/begin", "sys/loader/chunk", "sys/loader/commit",
    "sys/payload/start", "sys/payload/stop", "sys/payload/bind",
    "sys/fw/begin", "sys/fw/chunk", "sys/fw/commit", "sys/fw/reboot", "sys/fw/confirm", "sys/fw/abort",
]
# The browser only probes: loader/* and payload/* are in its negative cases.
WS_KEYS = ["sys/info", "sys/manifest", "sys/manifest/cm", "sys/trust/info"]
NEVER_KEYS = ["sys/trust/claim", "sys/log"]
ERR_KEY = "sys/payload/start"  # case 8: this one replies with an error


def device(sess, node):
    """Queryables on every key, bare and per-node, replying `<node>:<key>`."""
    qs = []
    for key in TOOL_KEYS + NEVER_KEYS:
        for k in (key, f"@mw/node/{node}/{key}"):
            def cb(q, k=k, key=key):
                if key == ERR_KEY:
                    q.reply_err(f"{node}:Denied")
                else:
                    q.reply(k, f"{node}:{key}")
            qs.append(sess.declare_queryable(k, cb))
    return qs


def ask(sess, sel):
    """(sorted ok payloads, sorted error payloads) of one get."""
    oks, errs = [], []
    for r in sess.get(sel, target=zenoh.QueryTarget.ALL,
                      consolidation=zenoh.ConsolidationMode.NONE, timeout=TIMEOUT):
        if r.ok is not None:
            oks.append(r.ok.payload.to_string())
        else:
            errs.append(r.err.payload.to_string())
    return sorted(oks), sorted(errs)


class Sink:
    def __init__(self, sess, key):
        self.got = []
        self.sub = sess.declare_subscriber(key, lambda s: self.got.append(
            (str(s.key_expr), s.payload.to_string())))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--certs", required=True)
    p.add_argument("--root", required=True, help="the mesh root certificate")
    p.add_argument("--tls", required=True)
    p.add_argument("--ws", required=True)
    p.add_argument("--edge", required=True)
    p.add_argument("--devices", choices=["client", "router"], default="client")
    a = p.parse_args()

    if a.devices == "client":
        d1 = session(a.tls, a.certs, "kd240-t1", a.root)
        d2 = session(a.tls, a.certs, "kd240-t1", a.root)
    else:
        d1 = session(a.edge)
        d2 = session(a.edge)
    tool = session(a.tls, a.certs, "tool-t1", a.root)
    ws = session(a.ws)
    obs = session(a.tls, a.certs, "kd240-observer", a.root)
    keep = device(d1, A1) + device(d2, A2)

    tool_state = Sink(tool, "app/proc/x/state")
    ws_state = Sink(ws, "app/proc/x/state")
    # Exact keys, not app/**: behind a router, only subscriptions the ACL
    # lets out to the KD240 (kd-subscribers) make it forward puts at all.
    obs_keys = ["app/proc/x/state", "app/proc/x/cmd", "app/proc/x/program", "app/unit/x"]
    obs_sinks = [Sink(obs, k) for k in obs_keys]
    time.sleep(1.5)  # declarations propagate

    results = []

    def check(name, got, want):
        good = got == want
        results.append(good)
        print(f"{'ok  ' if good else 'BAD '} {name}: got {got}" + ("" if good else f", want {want}"))

    none = ([], [])
    both_ok = lambda v: ([f"{A1}:{v}", f"{A2}:{v}"], [])
    one_ok = lambda v: ([f"{A1}:{v}"], [])

    # 1. per-node query from the tool
    check("1 tool @mw/node/a1/sys/info", ask(tool, f"@mw/node/{A1}/sys/info"), one_ok("sys/info"))
    check("1 tool bare sys/info (blueprint: denied)", ask(tool, "sys/info"), none)
    # 2. claim stays local
    check("2 tool sys/trust/claim", ask(tool, f"@mw/node/{A1}/sys/trust/claim"), none)
    # 3. wildcard over nodes
    check("3 tool @mw/node/*/sys/info", ask(tool, "@mw/node/*/sys/info"), both_ok("sys/info"))
    check("3 tool @mw/node/** (wide, not covered)", ask(tool, "@mw/node/**"), none)
    check("3 tool sys/log (not listed)", ask(tool, f"@mw/node/{A1}/sys/log"), none)
    # every listed key, so a typo in the config fails here
    for k in TOOL_KEYS:
        want = ([], [f"{A1}:Denied"]) if k == ERR_KEY else one_ok(k)
        check(f"  tool {k}", ask(tool, f"@mw/node/{A1}/{k}"), want)
    # 8. a device's error reply
    check("8 tool payload/start error reply", ask(tool, f"@mw/node/{A1}/sys/payload/start"),
          ([], [f"{A1}:Denied"]))
    check("8 tool */payload/start error replies", ask(tool, "@mw/node/*/sys/payload/start"),
          ([], [f"{A1}:Denied", f"{A2}:Denied"]))
    if a.devices == "client":  # behind a router, the edge answers locally
        check("  device a1 queries device a2", ask(d1, f"@mw/node/{A2}/sys/info"), none)
    # 7. A board may declare a queryable under @mw/node/*/sys/** (kd-announce)
    # and reply there (kd-replies), so a tool asking the wildcard sees a node
    # it has never heard of. That is the CA-trust admission the boards keep:
    # a kd240- chain to the root needs no entry anywhere in this repo.
    extra = d1.declare_queryable(f"@mw/node/{'f' * 16}/sys/info",
                                 lambda q: q.reply(q.key_expr, "extra-board"))
    time.sleep(0.5)
    check("7 a board's queryable is visible to a tool", ask(tool, "@mw/node/*/sys/info"),
          (sorted([f"{A1}:sys/info", f"{A2}:sys/info", "extra-board"]), []))
    del extra
    time.sleep(0.5)
    # 6. browser
    check("6 ws sys/info", ask(ws, f"@mw/node/{A1}/sys/info"), one_ok("sys/info"))
    for k in WS_KEYS:
        want = ([], [f"{A1}:Denied"]) if k == ERR_KEY else one_ok(k)
        check(f"6 ws {k}", ask(ws, f"@mw/node/{A1}/{k}"), want)
    for k in TOOL_KEYS + NEVER_KEYS:
        if k not in WS_KEYS:
            check(f"6 ws {k} (not listed)", ask(ws, f"@mw/node/{A1}/{k}"), none)
    check("6 ws bare sys/info", ask(ws, "sys/info"), none)

    # A prefix queryable, as the RT1050 firmware declares (@mw/node/<id>/sys/**):
    # visible, and still only the listed keys reach it.
    A3 = "00000000000000a3"
    pre = d2.declare_queryable(f"@mw/node/{A3}/sys/**",
                               lambda q: q.reply(q.key_expr, f"{A3}:{q.key_expr}"))
    time.sleep(0.5)
    check("  tool query on a prefix queryable", ask(tool, f"@mw/node/{A3}/sys/info"),
          ([f"{A3}:@mw/node/{A3}/sys/info"], []))
    check("  ws query on a prefix queryable", ask(ws, f"@mw/node/{A3}/sys/manifest"),
          ([f"{A3}:@mw/node/{A3}/sys/manifest"], []))
    check("  tool claim on a prefix queryable", ask(tool, f"@mw/node/{A3}/sys/trust/claim"), none)
    check("  ws fw/begin on a prefix queryable", ask(ws, f"@mw/node/{A3}/sys/fw/begin"), none)
    del pre

    # 4/5. publications: (session, key, payload, allowed in?). Each denied
    # put would reach the observer if the ACL let it in. A board's put on
    # app/proc/*/state is allowed by kd-publish; cmd and program are in no
    # allow rule, and app/unit is denied by deny-unit-writes in every
    # policy. A tool now has NO ingress put rule at all -- p-tool never had
    # one, and the kd240 subject it used to match by accident is a different
    # listener now -- so every one of its puts is stopped.
    puts = [
        (d1, "app/proc/x/state", "d-state", True),
        (d1, "app/proc/x/cmd", "d-cmd", False),
        (d1, "app/proc/x/program", "d-program", False),
        (d1, "app/unit/x", "d-unit", False),
        (tool, "app/proc/x/state", "t-state", False),
        (tool, "app/proc/x/cmd", "t-cmd", False),
        (tool, "app/proc/x/program", "t-program", False),
        (tool, "app/unit/x", "t-unit", False),
        (ws, "app/proc/x/cmd", "w-cmd", False),
        (ws, "app/proc/x/state", "w-state", False),
        (ws, "app/unit/x", "w-unit", False),
    ]
    for sess, key, payload, _ in puts:
        sess.put(key, payload)
    time.sleep(1.0)
    seen = {g for sink in obs_sinks for g in sink.got}
    who = {id(d1): "device", id(tool): "tool", id(ws): "ws"}
    for sess, key, payload, allowed in puts:
        check(f"{'5' if allowed else '4'} {who[id(sess)]} put {key} {'reaches' if allowed else 'stopped'}",
              (key, payload) in seen, allowed)
    # A session's own puts reach its own subscribers inside the session, so
    # only the other sessions' payloads count.
    foreign = lambda sink, own: [g for g in sink.got if g[1] not in own]
    # tool-receive carries the state puts the router admits to the tool.
    check("5 tool receives device state", sorted(foreign(tool_state, {"t-state"})),
          [("app/proc/x/state", "d-state")])
    check("6 ws does not receive state", foreign(ws_state, {"w-state"}), [])

    del keep
    for s in (d1, d2, tool, ws, obs):
        s.close()
    print(f"{results.count(True)}/{len(results)} cases as expected")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
