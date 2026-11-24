#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

#
# Substitutes the ${Placeholder} tokens in k8s/*.yaml with CDK's stack outputs and
# writes the result to STDOUT.
#
#   THIS SCRIPT DOES NOT APPLY ANYTHING.
#
# It never contacts the cluster: no kubectl, no helm, no aws. It reads files and
# writes to stdout. YOU pipe it into kubectl or helm, in the order documented in
# k8s/README.md -- that is the point of the CDK/kubectl split, and this script
# exists only so the YAML can stay readable
# instead of being generated in Python.
#
# Usage:
#   cdk deploy --outputs-file k8s/outputs.json         # once, after any deploy
#
#   ./k8s/render.sh k8s/az-rebalancer | kubectl apply -f -
#   ./k8s/render.sh k8s/karpenter/values.yaml | helm install karpenter ... -f -
#   ./k8s/render.sh k8s/demo/20-deployment.yaml        # just read it
#   ./k8s/render.sh --check                            # every token resolves?
#
# Stdout, not a k8s/rendered/ directory, so there is only ever one copy of each
# manifest on disk. Substituting in place would be worse than either: it destroys
# the token, so the file can only be rendered once and now contains one account's
# role ARNs.
#
# A placeholder's name IS its CloudFormation output name -- there is no mapping
# table to drift. ${ClusterName} means "the output called ClusterName". A token
# with no matching output is a hard error naming the file and the token, never a
# silently empty value.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

python3 - "$@" <<'PY'
import json, os, re, signal, sys

# Die quietly on SIGPIPE. This script's whole job is to be the left side of a pipe,
# so if `kubectl apply -f -` exits early the useful error is kubectl's -- not a
# Python BrokenPipeError traceback printed on top of it.
signal.signal(signal.SIGPIPE, signal.SIG_DFL)

args = sys.argv[1:]
check_only = "--check" in args
targets = [a for a in args if not a.startswith("-")]
if not targets:
    # No arguments means every manifest, which is only useful with --check.
    targets = ["k8s"]

token = re.compile(r"\$\{([A-Za-z][A-Za-z0-9_]*)\}")

try:
    with open("k8s/outputs.json") as fh:
        stacks = json.load(fh)          # {stack: {output: value}}
except FileNotFoundError:
    sys.exit("ERROR: k8s/outputs.json not found. Run:\n"
             "       cdk deploy --outputs-file k8s/outputs.json")

# `--outputs-file` always nests outputs under their stack name; there is exactly
# one stack (cdk/az_affinity/stack.py), so drop the level. Asserted rather than
# assumed: with two stacks a name could resolve to two different values, and a
# placeholder's name has to identify exactly one output.
if len(stacks) != 1:
    sys.exit("ERROR: k8s/outputs.json describes %d stacks (%s); expected exactly "
             "1.\n       Regenerate it with `cdk deploy --outputs-file "
             "k8s/outputs.json`." % (len(stacks), ", ".join(sorted(stacks)) or "none"))
values = next(iter(stacks.values()))
# Values that only exist at apply time, not as stack outputs (e.g. WriterAz, the
# Aurora writer's current AZ) come from the environment: `WriterAz=us-east-1b
# ./k8s/render.sh ...`. ./demo.sh apply sets it for you.
APPLY_TIME = ("WriterAz", "DemoImageTag", "RebalancerImageTag")
values.update({k: v for k, v in os.environ.items() if k in APPLY_TIME and v})
if check_only:
    for k in APPLY_TIME:
        values.setdefault(k, "<set at apply time>")


def files(path):
    if os.path.isfile(path):
        return [path]
    found = []
    for dirpath, _dirnames, filenames in os.walk(path):
        found += [os.path.join(dirpath, f)
                  for f in sorted(filenames) if f.endswith((".yaml", ".yml"))]
    return sorted(found)


selected = [f for target in targets for f in files(target)]
if not selected:
    sys.exit("ERROR: no .yaml files under %s" % ", ".join(targets))

out = []
for path in selected:
    with open(path) as fh:
        text = token.sub(lambda m: values.get(m.group(1), m.group(0)), fh.read())
    missing = sorted(set(token.findall(text)))
    if missing:
        if set(missing) <= set(APPLY_TIME):
            sys.exit("ERROR: %s needs %s (set at apply time).\n"
                     "       Use ./demo.sh apply, or set them in the environment."
                     % (path, ", ".join(missing)))
        sys.exit("ERROR: %s: no stack output named %s.\n"
                 "       Add a CfnOutput with that exact name, or fix the "
                 "placeholder." % (path, ", ".join(missing)))
    out.append(text)

if check_only:
    print("Every placeholder in %d file(s) resolves. Nothing written, nothing "
          "applied." % len(selected), file=sys.stderr)
else:
    # Documents joined with an explicit `---` so several files can be piped into
    # one `kubectl apply -f -`. Harmless for a single file, and helm ignores a
    # leading separator in a values file.
    sys.stdout.write("\n---\n".join(t.rstrip("\n") + "\n" for t in out))
PY
