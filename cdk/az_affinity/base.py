# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Shared base for the four constructs that make up `AzAffinityStack`.

These are `Construct`s, not `Stack`s, because this system is one stack (see
`stack.py`). The only thing they lose by not being stacks is `self.region` /
`self.account` / `self.partition`, which several of them use to build ARNs by
hand -- so this base gives those back, resolved from the enclosing stack.

Nothing else belongs here. It is a shim, not a framework.
"""
from aws_cdk import Stack
from constructs import Construct


class StackScoped(Construct):
    """A construct that can read its enclosing stack's environment.

    `Stack.of(self)` walks up the construct tree, so these resolve to the one
    `AzAffinityStack` regardless of how deeply the construct is nested.
    """

    @property
    def region(self) -> str:
        return Stack.of(self).region

    @property
    def account(self) -> str:
        return Stack.of(self).account

    @property
    def partition(self) -> str:
        return Stack.of(self).partition
