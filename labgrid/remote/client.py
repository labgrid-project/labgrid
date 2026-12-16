"""The remote.client module contains the functionality to connect to a
coordinator, acquire a place and interact with the connected resources"""

import argparse
import asyncio
import contextlib
import enum
import fcntl
import io
import os
import pathlib
import re
import subprocess
import traceback
import logging
import signal
import sys
import shlex
import termios
import tty
import shutil
import tempfile
import json
import itertools
import ipaddress
import warnings
from textwrap import indent
from socket import gethostname, gethostbyname
from getpass import getuser
from collections import defaultdict, OrderedDict
from datetime import datetime
from pprint import pformat
from typing import Any, Dict

import attr
import grpc

from labgrid.remote.grpc.interceptor.client import (
    IdentityClientStreamStreamInterceptor,
    IdentityClientUnaryUnaryInterceptor,
)

from .common import (
    ResourceEntry,
    ResourceMatch,
    Place,
    Reservation,
    ReservationState,
    TAG_KEY,
    TAG_VAL,
    queue_as_aiter,
    get_client_credentials,
)
from .. import Environment, Target, target_factory
from ..exceptions import NoDriverFoundError, NoResourceFoundError, InvalidConfigError
from .generated import labgrid_coordinator_pb2, labgrid_coordinator_pb2_grpc
from ..resource.remote import RemotePlaceManager, RemotePlace
from ..util import diff_dict, flat_dict, dump, atomic_replace, labgrid_version, Timeout, load
from ..util.proxy import proxymanager
from ..util.ssh import sshmanager
from ..util.helper import processwrapper
from ..util.loop import ensure_event_loop
from ..driver import Mode, ExecutionError
from ..logging import basicConfig, StepLogger

# This is a workround for the gRPC issue
# https://github.com/grpc/grpc/issues/38679.
# Since Python 3.12, an empty exception message is printed from gRPC
# during shutdown, although nothing seems to go wrong. As this is
# confusing for users, suppress the message by adding an indirection.
sys.excepthook = lambda type, value, traceback: sys.__excepthook__(type, value, traceback)


class Error(Exception):
    def __str__(self):
        return f"Error: {' '.join(self.args)}"


class UserError(Error):
    pass


class ServerError(Error):
    pass


class InteractiveCommandError(Error):
    def __init__(self: Error, msg: str, exitcode: int):
        super(InteractiveCommandError, self).__init__(msg)
        self.exitcode = exitcode


class ErrorGroup(ExceptionGroup):
    def __str__(self):
        # TODO: drop pylint disable once https://github.com/pylint-dev/pylint/issues/8985 is fixed
        errors_combined = "\n".join(f"- {' '.join(e.args)}" for e in self.exceptions)  # pylint: disable=not-an-iterable
        return f"{self.message}:\n{errors_combined}"


def _get_reservation_id_from_env():
    reservation_id = os.environ.get("LG_RESERVATION")
    legacy_reservation_id = os.environ.get("LG_TOKEN")
    if reservation_id:
        if legacy_reservation_id and legacy_reservation_id != reservation_id:
            print(
                "warning: LG_RESERVATION and deprecated LG_TOKEN are set to different values; using LG_RESERVATION",
                file=sys.stderr,
            )
        return reservation_id

    if legacy_reservation_id:
        print("warning: LG_TOKEN is deprecated; use LG_RESERVATION instead", file=sys.stderr)
    return legacy_reservation_id


# status, attribute, window size and colour queries the terminal replies to
TERMINAL_QUERIES = re.compile(rb"\x1b\[[?>=]?[0-9;]*[cn]|\x1b\[1[489]t|\x1b\][0-9;]*;\?(?:\x07|\x1b\\)")


@attr.s(eq=False)
class ClientSession:
    """The ClientSession encapsulates all the actions a Client can invoke on
    the coordinator."""

    address = attr.ib(validator=attr.validators.instance_of(str))
    credentials = attr.ib(
        default=None,
        kw_only=True,
        validator=attr.validators.optional(attr.validators.instance_of(grpc.ChannelCredentials)),
    )
    loop = attr.ib(validator=attr.validators.instance_of(asyncio.BaseEventLoop))
    env = attr.ib(default=None, validator=attr.validators.optional(attr.validators.instance_of(Environment)))
    role = attr.ib(default=None, validator=attr.validators.optional(attr.validators.instance_of(str)))
    prog = attr.ib(default=None, validator=attr.validators.optional(attr.validators.instance_of(str)))
    args = attr.ib(default=None, validator=attr.validators.optional(attr.validators.instance_of(argparse.Namespace)))
    monitor = attr.ib(default=False, validator=attr.validators.instance_of(bool))
    _subscribe_resources = attr.ib(
        default=True, kw_only=True, alias="_subscribe_resources", validator=attr.validators.instance_of(bool)
    )

    def gethostname(self):
        return os.environ.get("LG_HOSTNAME", gethostname())

    def getuser(self):
        return os.environ.get("LG_USERNAME", getuser())

    def __attrs_post_init__(self):
        """Actions which are executed if a connection is successfully opened."""
        self.stopping = asyncio.Event()

        # It seems since https://github.com/grpc/grpc/pull/34647, the
        # ping_timeout_ms default of 60 seconds overrides keepalive_timeout_ms,
        # so set it as well.
        # Use GRPC_VERBOSITY=DEBUG GRPC_TRACE=http_keepalive for debugging.
        channel_options = [
            ("grpc.keepalive_time_ms", 7500),  # 7.5 seconds
            ("grpc.keepalive_timeout_ms", 10000),  # 10 seconds
            ("grpc.http2.ping_timeout_ms", 10000),  # 10 seconds
            ("grpc.http2.max_pings_without_data", 0),  # no limit
        ]

        identity = {
            "username": self.getuser(),
            "hostname": self.gethostname(),
            "user_agent": f"labgrid-client {labgrid_version()}",
        }
        interceptors = [
            IdentityClientUnaryUnaryInterceptor(**identity),
            IdentityClientStreamStreamInterceptor(**identity),
        ]

        if self.credentials:
            self.channel = grpc.aio.secure_channel(
                target=self.address,
                credentials=self.credentials,
                options=channel_options,
                interceptors=interceptors,
            )
        else:
            self.channel = grpc.aio.insecure_channel(
                target=self.address,
                options=channel_options,
                interceptors=interceptors,
            )

        self.stub = labgrid_coordinator_pb2_grpc.CoordinatorStub(self.channel)

        self.out_queue = asyncio.Queue()
        self.stream_call = None
        self.pump_task = None
        self.sync_id = itertools.count(start=1)
        self.sync_events = {}

        self.logger = logging.getLogger("ClientSession")

    async def start(self):
        """Starts receiving resource and place updates from the coordinator."""
        self.resources = {}
        self.places = {}

        self.pump_task = self.loop.create_task(self.message_pump())
        msg = labgrid_coordinator_pb2.ClientInMessage()
        msg.startup.version = labgrid_version()
        msg.startup.name = f"{self.gethostname()}/{self.getuser()}"
        self.out_queue.put_nowait(msg)
        msg = labgrid_coordinator_pb2.ClientInMessage()
        msg.subscribe.all_places = True
        self.out_queue.put_nowait(msg)
        if self._subscribe_resources:
            msg = labgrid_coordinator_pb2.ClientInMessage()
            msg.subscribe.all_resources = True
            self.out_queue.put_nowait(msg)
        await self.sync_with_coordinator()
        if self.stopping.is_set():
            raise ServerError("Could not connect to coordinator")

    async def stop(self):
        """Stops stream for resource and place updates started with ClientSession.start()."""
        self.out_queue.put_nowait(None)  # let the sender side exit gracefully
        if self.stream_call:
            self.stream_call.cancel()
        try:
            await self.pump_task
        except asyncio.CancelledError:
            pass
        self.cancel_pending_syncs()

    async def close(self):
        """Closes the channel to the coordinator."""
        await self.channel.close()

    async def sync_with_coordinator(self):
        """Wait for coordinator to process all previous messages in stream."""
        identifier = next(self.sync_id)
        event = self.sync_events[identifier] = asyncio.Event()
        msg = labgrid_coordinator_pb2.ClientInMessage()
        msg.sync.id = identifier
        self.logger.debug("sending sync %s", identifier)
        self.out_queue.put_nowait(msg)
        await event.wait()
        if self.stopping.is_set():
            self.logger.debug("sync %s failed", identifier)
        else:
            self.logger.debug("received sync %s", identifier)
        return not self.stopping.is_set()

    def cancel_pending_syncs(self):
        """Cancel all pending ClientSession.sync_with_coordinator() calls."""
        assert self.stopping.is_set()  # only call when something has gone wrong
        while True:
            try:
                identifier, event = self.sync_events.popitem()
                self.logger.debug("cancelling %s %s", identifier, event)
                event.set()
            except KeyError:
                break

    async def message_pump(self):
        """Task for receiving resource and place updates."""
        got_message = False
        try:
            self.stream_call = call = self.stub.ClientStream(queue_as_aiter(self.out_queue, self.logger))
            async for out_msg in call:
                out_msg: labgrid_coordinator_pb2.ClientOutMessage
                got_message = True
                self.logger.debug("out_msg from coordinator: %s", out_msg)
                for update in out_msg.updates:
                    update_kind = update.WhichOneof("kind")
                    if update_kind == "resource":
                        resource: labgrid_coordinator_pb2.Resource = update.resource
                        await self.on_resource_changed(
                            resource.path.exporter_name,
                            resource.path.group_name,
                            resource.path.resource_name,
                            ResourceEntry.data_from_pb2(resource),
                        )
                    elif update_kind == "del_resource":
                        resource_path: labgrid_coordinator_pb2.Resource.Path = update.del_resource
                        await self.on_resource_changed(
                            resource_path.exporter_name, resource_path.group_name, resource_path.resource_name, {}
                        )
                    elif update_kind == "place":
                        place = update.place
                        await self.on_place_changed(place)
                    elif update_kind == "del_place":
                        place_name = update.del_place
                        await self.on_place_deleted(place_name)
                    else:
                        self.logger.warning("unknown update from coordinator! %s", update_kind)
                if out_msg.HasField("sync"):
                    event = self.sync_events.pop(out_msg.sync.id)
                    event.set()
        except grpc.aio.AioRpcError as e:
            if e.code() == grpc.StatusCode.UNAVAILABLE:
                if got_message:
                    self.logger.error("coordinator became unavailable: %s", e.details())
                else:
                    self.logger.error("coordinator is unavailable: %s", e.details())
            else:
                self.logger.exception("unexpected grpc error in coordinator message pump task")
        except Exception:
            self.logger.exception("error in coordinator message pump task")
        finally:
            self.stopping.set()
            self.out_queue.put_nowait(None)  # let the sender side exit gracefully
            self.cancel_pending_syncs()

    async def on_resource_changed(self, exporter, group_name, resource_name, resource):
        group = self.resources.setdefault(exporter, {}).setdefault(group_name, {})
        # Do not replace the ResourceEntry object, as other components may keep
        # a reference to it and want to see changes.
        if resource_name not in group:
            old = None
            group[resource_name] = ResourceEntry(resource)
        else:
            old = group[resource_name].data
            group[resource_name].data = resource
            if not resource:
                # resource was deleted (exporter disconnected), remove it
                del group[resource_name]
        if self.monitor:
            if "cls" in resource and not old:
                print(f"Resource {exporter}/{group_name}/{resource['cls']}/{resource_name} created: {resource}")
            elif "cls" in resource and old:
                print(f"Resource {exporter}/{group_name}/{resource['cls']}/{resource_name} changed:")
                for k, v_old, v_new in diff_dict(flat_dict(old), flat_dict(resource)):
                    print(f"  {k}: {v_old} -> {v_new}")
            else:
                print(f"Resource {exporter}/{group_name}/???/{resource_name} deleted")

    async def on_place_changed(self, place_pb2: labgrid_coordinator_pb2.Place):
        name = place_pb2.name

        if name not in self.places:
            self.places[name] = Place.from_pb2(place_pb2)
            if self.monitor:
                print(f"Place {name} created: {place_pb2}")
        else:
            place = self.places[name]
            old = flat_dict(place.asdict())
            place.update_from_pb2(place_pb2)
            new = flat_dict(place.asdict())
            if self.monitor:
                print(f"Place {name} changed:")
                for k, v_old, v_new in diff_dict(old, new):
                    print(f"  {k}: {v_old} -> {v_new}")

    async def on_place_deleted(self, name: str):
        del self.places[name]
        if self.monitor:
            print(f"Place {name} deleted")

    async def do_monitor(self):
        self.monitor = True
        await self.stopping.wait()

    async def complete(self):
        if self.args.type == "resources":
            for exporter, groups in sorted(self.resources.items()):
                for group_name, group in sorted(groups.items()):
                    for _, resource in sorted(group.items()):
                        print(f"{exporter}/{group_name}/{resource.cls}")
        elif self.args.type == "places":
            for name in sorted(self.places.keys()):
                print(name)
        elif self.args.type == "matches":
            place = self.get_place()
            for match in place.matches:
                print(repr(match))
        elif self.args.type == "match-names":
            place = self.get_place()
            match_names = {match.rename for match in place.matches if match.rename is not None}
            print("\n".join(match_names))

    def _get_places_by_resource(self, resource_path):
        """Yield Place objects that match the given resource path"""
        for place in self.places.values():
            match = place.getmatch(resource_path)
            if match:
                yield place

    async def print_resources(self):
        """Print out the resources"""
        try:
            match = ResourceMatch.fromstr(self.args.match) if self.args.match else None
        except ValueError as e:
            raise UserError(str(e)) from e

        # filter self.resources according to the arguments
        nested = lambda: defaultdict(nested)
        filtered = nested()
        for exporter, groups in sorted(self.resources.items()):
            if self.args.exporter and exporter != self.args.exporter:
                continue
            for group_name, group in sorted(groups.items()):
                for resource_name, resource in sorted(group.items()):
                    if not (resource.avail or self.args.verbose >= 2):
                        continue
                    if self.args.acquired and resource.acquired is None:
                        continue
                    if match and not match.ismatch((exporter, group_name, resource.cls, resource_name)):
                        continue

                    filtered[exporter][group_name][resource_name] = resource

        # print the filtered resources
        if self.args.verbose and not self.args.sort_by_matched_place_change:
            for exporter, groups in sorted(filtered.items()):
                print(f"Exporter '{exporter}':")
                for group_name, group in sorted(groups.items()):
                    print(f"  Group '{group_name}' ({exporter}/{group_name}/*):")
                    for resource_name, resource in sorted(group.items()):
                        print(
                            "    Resource '{res}' ({exporter}/{group}/{res_cls}[/{res}]):".format(
                                res=resource_name, exporter=exporter, group=group_name, res_cls=resource.cls
                            )
                        )
                        print(indent(pformat(resource.asdict()), prefix="      "))
        else:
            results = []
            for exporter, groups in sorted(filtered.items()):
                for group_name, group in sorted(groups.items()):
                    for resource_name, resource in sorted(group.items()):
                        if self.args.sort_by_matched_place_change:
                            resource_path = (exporter, group_name, resource.cls, resource_name)
                            places = list(self._get_places_by_resource(resource_path))
                            # most recently changed place last
                            places = sorted(places, key=lambda p: p.changed, reverse=True)
                        else:
                            places = None

                        results.append((places, exporter, group_name, resource.cls))

            results = sorted(results, key=lambda res: res[0][0].changed if res[0] else 0)

            for places, exporter, group_name, resource_cls in results:
                if self.args.sort_by_matched_place_change:
                    places_strs = [f"{p.name}: {datetime.fromtimestamp(p.changed):%Y-%m-%d}" for p in places]
                    places_info = ", ".join(places_strs) if places_strs else "not used by any place"

                else:
                    places_info = None

                line = f"{exporter}/{group_name}/{resource_cls}"
                if places_info is not None:
                    print(f"{line:<50s} {places_info}")
                else:
                    print(line)

    async def print_places(self):
        """Print out the places"""
        if self.args.sort_last_changed:
            places = sorted(self.places.items(), key=lambda p: p[1].changed)
        else:
            places = sorted(self.places.items())

        for name, place in places:
            if self.args.acquired and place.acquired is None:
                continue
            if self.args.released and place.acquired:
                continue
            if self.args.verbose:
                print(f"Place '{name}':")
                place.show(level=1)
            else:
                line = f"{name}"

                if place.aliases:
                    line += f" ({' '.join(place.aliases)})"

                print(f"{line:<40s} {place.comment}")

    def print_who(self):
        """Print acquired places by user"""
        result = ["User Host Place Changed".split()]
        if self.args.show_exporters:
            result[0].append("Exporters")

        for name, place in self.places.items():
            if place.acquired is None:
                continue
            host, user = place.acquired.split("/")
            result.append([user, host, name, str(datetime.fromtimestamp(place.changed))])
            if self.args.show_exporters:
                exporters = {resource_path[0] for resource_path in place.acquired_resources}
                result[-1].append(", ".join(sorted(exporters)))
        result[1:] = sorted(result[1:])

        widths = [max(map(len, c)) for c in zip(*result)]
        layout = []
        for i, w in enumerate(widths):
            layout.append("{%i:<%is}" % (i, w))
        layout = "  ".join(layout)

        for entry in result:
            print(layout.format(*entry))

    def _match_places(self, pattern):
        """search for substring matches of pattern in place names and aliases

        Aliases in the format "namespace:alias" only match if the namespace is
        the current user name.
        """
        result = set()

        # reservation id lookup
        reservation_id = None
        if pattern.startswith("+"):
            reservation_id = pattern[1:]
            if not reservation_id:
                reservation_id = _get_reservation_id_from_env()
            if not reservation_id:
                return []
            for name, place in self.places.items():
                if place.reservation == reservation_id:
                    result.add(name)
            if not result:
                raise UserError(f"reservation id {reservation_id} matches nothing")
            return list(result)

        # name and alias lookup
        for name, place in self.places.items():
            if pattern in name:
                result.add(name)
            for alias in place.aliases:
                if ":" in alias:
                    namespace, alias = alias.split(":", 1)
                    if namespace != self.getuser():
                        continue
                    if alias == pattern:  # prefer user namespace
                        return [name]
                if pattern in alias:
                    result.add(name)
        return list(result)

    def _check_allowed(self, place):
        if not place.acquired:
            raise UserError(f"place {place.name} is not acquired")
        if f"{self.gethostname()}/{self.getuser()}" not in place.allowed:
            host, user = place.acquired.split("/")
            if user != self.getuser():
                raise UserError(
                    f"place {place.name} is not acquired by your user, acquired by {user}. To work simultaneously, {user} can execute labgrid-client -p {place.name} share {self.gethostname()}/{self.getuser()}"
                )
            if host != self.gethostname():
                raise UserError(
                    f"place {place.name} is not acquired on this computer, acquired on {host}. To share with this host, use labgrid-client -p {place.name} share {self.gethostname()}/{self.getuser()} on the other host"
                )

    def get_place(self, place=None):
        pattern = place or self.args.place
        if pattern is None:
            raise UserError("place pattern not specified")
        places = self._match_places(pattern)
        if not places:
            raise UserError(f"place pattern {pattern} matches nothing")
        if pattern in places:
            return self.places[pattern]
        if len(places) > 1:
            raise UserError(f"pattern {pattern} matches multiple places ({', '.join(places)})")
        return self.places[places[0]]

    def get_place_names_from_env(self):
        """Returns a list of RemotePlace names found in the environment config."""
        places = []
        for role_config in self.env.config.get_targets().values():
            resources, _ = target_factory.normalize_config(role_config)
            remote_places = resources.get("RemotePlace", [])
            for place in remote_places:
                places.append(place)

        return places

    def get_idle_place(self, place=None):
        place = self.get_place(place)
        if place.acquired:
            err = "This operation requires the place to be idle."
            if place.acquired == self.gethostname() + "/" + self.getuser():
                raise UserError(f"{err} Please release {place.name}.")
            else:
                raise UserError(f"{err} Place {place.name} is acquired by {place.acquired}.")
        return place

    def get_acquired_place(self, place=None):
        place = self.get_place(place)
        self._check_allowed(place)
        return place

    async def print_place(self):
        """Print out the current place and related resources"""
        place = self.get_place()
        print(f"Place '{place.name}':")
        place.show(level=1)
        if place.acquired:
            for resource_path in place.acquired_resources:
                (exporter, group_name, cls, resource_name) = resource_path
                match = place.getmatch(resource_path)
                name = resource_name
                if match.rename:
                    name = match.rename
                try:
                    resource = self.resources[exporter][group_name][resource_name]
                except KeyError:
                    print(f"Orphaned resource '{name}' ({exporter}/{group_name}/{cls}/{resource_name})")
                    continue
                print(f"Acquired resource '{name}' ({exporter}/{group_name}/{resource.cls}/{resource_name}):")  # pylint: disable=line-too-long
                print(indent(pformat(resource.asdict()), prefix="  "))
                assert resource.cls == cls
        else:
            for exporter, groups in sorted(self.resources.items()):
                for group_name, group in sorted(groups.items()):
                    for resource_name, resource in sorted(group.items()):
                        resource_path = (exporter, group_name, resource.cls, resource_name)
                        match = place.getmatch(resource_path)
                        if match is None:
                            continue
                        name = resource_name
                        if match.rename:
                            name = match.rename
                        print(f"Matching resource '{name}' ({exporter}/{group_name}/{resource.cls}/{resource_name}):")  # pylint: disable=line-too-long
                        print(indent(pformat(resource.asdict()), prefix="  "))

    async def _call_with_fallback(self, rpc, request, fallback_rpc, fallback_request):
        """Use the legacy RPC only when the coordinator does not implement the new one."""
        try:
            return await rpc(request)
        except grpc.aio.AioRpcError as e:
            if e.code() != grpc.StatusCode.UNIMPLEMENTED:
                raise
        return await fallback_rpc(fallback_request)

    async def create_place(self):
        """Create a place on the coordinator"""
        name = self.args.place
        if not name:
            raise UserError("missing place name. Set with -p <place> or via env var LG_PLACE")

        request = labgrid_coordinator_pb2.CreatePlaceRequest(name=name)
        try:
            await self._call_with_fallback(
                self.stub.CreatePlace,
                request,
                self.stub.AddPlace,
                labgrid_coordinator_pb2.AddPlaceRequest(name=name),
            )
            await self.sync_with_coordinator()
        except grpc.aio.AioRpcError as e:
            raise ServerError(e.details())

    async def del_place(self):
        """Delete a place from the coordinator"""
        place = self.get_idle_place()
        request = labgrid_coordinator_pb2.DeletePlaceRequest(name=place.name)
        try:
            await self.stub.DeletePlace(request)
            await self.sync_with_coordinator()
        except grpc.aio.AioRpcError as e:
            raise ServerError(e.details())

    async def add_alias(self):
        """Add an alias for a place on the coordinator"""
        place = self.get_idle_place()
        alias = self.args.alias

        request = labgrid_coordinator_pb2.AddPlaceAliasRequest(placename=place.name, alias=alias)

        try:
            await self.stub.AddPlaceAlias(request)
            await self.sync_with_coordinator()
        except grpc.aio.AioRpcError as e:
            raise ServerError(e.details())

    async def del_alias(self):
        """Delete an alias for a place from the coordinator"""
        place = self.get_idle_place()
        alias = self.args.alias

        request = labgrid_coordinator_pb2.DeletePlaceAliasRequest(placename=place.name, alias=alias)

        try:
            await self.stub.DeletePlaceAlias(request)
            await self.sync_with_coordinator()
        except grpc.aio.AioRpcError as e:
            raise ServerError(e.details())

    async def set_comment(self):
        """Set the comment on a place"""
        place = self.get_place()
        comment = " ".join(self.args.comment)

        request = labgrid_coordinator_pb2.SetPlaceCommentRequest(placename=place.name, comment=comment)

        try:
            await self.stub.SetPlaceComment(request)
            await self.sync_with_coordinator()
        except grpc.aio.AioRpcError as e:
            raise ServerError(e.details())

    async def set_tags(self):
        """Set the tags on a place"""
        place = self.get_place()
        tags = {}
        for pair in self.args.tags:
            try:
                k, v = pair.split("=")
            except ValueError:
                raise UserError(f"tag '{pair}' needs to match '<key>=<value>'")
            if not TAG_KEY.match(k):
                raise UserError(f"tag key '{k}' needs to match the rexex '{TAG_KEY.pattern}'")
            if not TAG_VAL.match(v):
                raise UserError(f"tag value '{v}' needs to match the rexex '{TAG_VAL.pattern}'")
            tags[k] = v

        request = labgrid_coordinator_pb2.SetPlaceTagsRequest(placename=place.name, tags=tags)

        try:
            await self.stub.SetPlaceTags(request)
            await self.sync_with_coordinator()
        except grpc.aio.AioRpcError as e:
            raise ServerError(e.details())

    async def add_match(self):
        """Add a match for a place, making fuzzy matching available to the
        client"""
        place = self.get_idle_place()
        for pattern in self.args.patterns:
            if not 2 <= pattern.count("/") <= 3:
                raise UserError(f"invalid pattern format '{pattern}' (use 'exporter/group/cls/name')")
            if place.hasmatch(pattern.split("/")):
                print(f"pattern '{pattern}' exists, skipping", file=sys.stderr)
                continue

            request = labgrid_coordinator_pb2.AddPlaceMatchRequest(placename=place.name, pattern=pattern)

            try:
                await self.stub.AddPlaceMatch(request)
                await self.sync_with_coordinator()
            except grpc.aio.AioRpcError as e:
                raise ServerError(e.details())

    async def del_match(self):
        """Delete a match for a place"""
        place = self.get_idle_place()
        for pattern in self.args.patterns:
            if not 2 <= pattern.count("/") <= 3:
                raise UserError(f"invalid pattern format '{pattern}' (use 'exporter/group/cls/name')")
            if not place.hasmatch(pattern.split("/")):
                print(f"pattern '{pattern}' not found, skipping", file=sys.stderr)

            request = labgrid_coordinator_pb2.DeletePlaceMatchRequest(placename=place.name, pattern=pattern)

            try:
                await self.stub.DeletePlaceMatch(request)
                await self.sync_with_coordinator()
            except grpc.aio.AioRpcError as e:
                raise ServerError(e.details())

    async def add_named_match(self):
        """Add a named match for a place.

        Fuzzy matching is not allowed to avoid accidental names conflicts."""
        place = self.get_idle_place()
        pattern = self.args.pattern
        name = self.args.name
        if not 2 <= pattern.count("/") <= 3:
            raise UserError(f"invalid pattern format '{pattern}' (use 'exporter/group/cls/name')")
        if "*" in pattern:
            raise UserError(f"invalid pattern '{pattern}' ('*' not allowed for named matches)")

        request = labgrid_coordinator_pb2.AddPlaceMatchRequest(placename=place.name, pattern=pattern, rename=name)

        try:
            await self.stub.AddPlaceMatch(request)
            await self.sync_with_coordinator()
        except grpc.aio.AioRpcError as e:
            raise ServerError(e.details())

    def check_matches(self, place):
        resources = []
        for exporter, groups in self.resources.items():
            for group_name, group in groups.items():
                for resource_name, resource in group.items():
                    resource_path = (exporter, group_name, resource.cls, resource_name)
                    resources.append(resource_path)

        match = place.unmatched(resources)
        if match:
            raise UserError(f"Match {match} has no matching remote resource")

    async def acquire(self):
        errors = []
        places = self.get_place_names_from_env() if self.env else [self.args.place]
        for place in places:
            try:
                await self._acquire_place(place)
            except Error as e:
                errors.append(e)

        if errors:
            if len(errors) == 1:
                raise errors[0]
            raise ErrorGroup("Multiple errors occurred during acquire", errors)

    async def _acquire_place(self, place):
        """Acquire a place, marking it unavailable for other clients"""
        place = self.get_place(place)
        if place.acquired:
            host, user = place.acquired.split("/")
            sharehelp = f"'labgrid-client -p {place.name} share {self.gethostname()}/{self.getuser()}' on {host}."
            if self.getuser() == user:
                if self.gethostname() == host:
                    raise UserError(f"You have already acquired place {place.name}.")
                else:
                    raise UserError(
                        f"You have already acquired place {place.name} on {host}. To work simultaneously, execute {sharehelp}"
                    )
            else:
                raise UserError(
                    f"Place {place.name} is already acquired by {place.acquired}. To work simultaneously, {user} can execute {sharehelp}"
                )
        if not self.args.allow_unmatched:
            self.check_matches(place)

        request = labgrid_coordinator_pb2.AcquirePlaceRequest(placename=place.name)

        try:
            await self.stub.AcquirePlace(request)
            await self.sync_with_coordinator()
            print(f"acquired place {place.name}")
        except grpc.aio.AioRpcError as e:
            raise ServerError(e.details())

    async def release(self):
        errors = []
        places = self.get_place_names_from_env() if self.env else [self.args.place]
        for place in places:
            try:
                await self._release_place(place)
            except Error as e:
                errors.append(e)

        if errors:
            if len(errors) == 1:
                raise errors[0]
            raise ErrorGroup("Multiple errors occurred during release", errors)

    async def _release_place(self, place):
        """Release a previously acquired place"""
        place = self.get_place(place)
        if not place.acquired:
            raise UserError(f"place {place.name} is not acquired")
        _, user = place.acquired.split("/")
        if user != self.getuser():
            if not self.args.kick:
                raise UserError(
                    f"place {place.name} is acquired by a different user ({place.acquired}), use --kick if you are sure"
                )  # pylint: disable=line-too-long
            print(f"warning: kicking user ({place.acquired})")

        request = labgrid_coordinator_pb2.ReleasePlaceRequest(placename=place.name)

        try:
            await self.stub.ReleasePlace(request)
            await self.sync_with_coordinator()
        except grpc.aio.AioRpcError as e:
            raise ServerError(e.details())

        print(f"released place {place.name}")

    async def release_from(self):
        """Release a place, but only if acquired by a specific user"""
        place = self.get_place()
        if not place.acquired:
            raise UserError(f"place {place.name} is not acquired")

        request = labgrid_coordinator_pb2.ReleasePlaceRequest(placename=place.name, fromuser=self.args.acquired)

        try:
            await self.stub.ReleasePlace(request)
            await self.sync_with_coordinator()
        except grpc.aio.AioRpcError as e:
            raise ServerError(e.details())

        print(f"{self.args.acquired} has released place {place.name}")

    async def share(self):
        """Share access to a previously acquired place with another user"""
        place = self.get_acquired_place()
        if "/" not in self.args.user:
            raise UserError(f"user {self.args.user} must be in <host>/<username> format")
        request = labgrid_coordinator_pb2.SharePlaceRequest(name=place.name, user=self.args.user)

        try:
            await self._call_with_fallback(
                self.stub.SharePlace,
                request,
                self.stub.AllowPlace,
                labgrid_coordinator_pb2.AllowPlaceRequest(placename=place.name, user=self.args.user),
            )
            await self.sync_with_coordinator()
        except grpc.aio.AioRpcError as e:
            raise ServerError(e.details())

        print(f"shared place {place.name} with {self.args.user}")

    async def unshare(self):
        """Remove another user's access to a previously acquired place"""
        place = self.get_acquired_place()
        if "/" not in self.args.user:
            raise UserError(f"user {self.args.user} must be in <host>/<username> format")
        request = labgrid_coordinator_pb2.UnsharePlaceRequest(name=place.name, user=self.args.user)

        try:
            await self.stub.UnsharePlace(request)
            await self.sync_with_coordinator()
        except grpc.aio.AioRpcError as e:
            if e.code() == grpc.StatusCode.UNIMPLEMENTED:
                raise ServerError("This coordinator does not support unshare; update the coordinator to use it") from e
            raise ServerError(e.details())

        print(f"unshared place {place.name} with {self.args.user}")

    def get_target_resources(self, place):
        self._check_allowed(place)
        resources = {}
        for resource_path in place.acquired_resources:
            match = place.getmatch(resource_path)
            (exporter, group_name, cls, resource_name) = resource_path
            name = resource_name
            if match.rename:
                name = match.rename
            try:
                resources[(name, cls)] = self.resources[exporter][group_name][resource_name]
            except KeyError:
                raise ServerError(f"place {place} has an orphaned resource (exporter {exporter} disconnected?)")

        return resources

    def get_target_config(self, place):
        config = {}
        resources = config["resources"] = []
        for (name, _), resource in self.get_target_resources(place).items():
            args = OrderedDict()
            if name != resource.cls:
                args["name"] = name
            args.update(resource.args)
            resources.append({resource.cls: args})
        return config

    def print_env(self):
        place = self.get_acquired_place()
        env = {"targets": {place.name: self.get_target_config(place)}}
        print(dump(env))

    def _prepare_manager(self):
        manager = RemotePlaceManager.get()
        manager.session = self
        manager.loop = self.loop

    def _get_target(self, place):
        self._prepare_manager()
        target = None
        if self.env:
            if self.role is None:
                self.role = find_role_by_place(self.env.config.get_targets(), place.name)
                if self.role is not None:
                    print(f"Selected role {self.role} from configuration file")
            target = self.env.get_target(self.role)
        if target:
            if self.args.state:
                strategy = target.get_driver("Strategy")
                if self.args.initial_state:
                    print(f"Setting initial state to {self.args.initial_state}")
                    strategy.force(self.args.initial_state)
                print(f"Transitioning into state {self.args.state}")
                strategy.transition(self.args.state)
                # deactivate console drivers so we are able to connect with microcom later
                try:
                    con = target.get_active_driver("ConsoleProtocol")
                    target.deactivate(con)
                except NoDriverFoundError:
                    pass
        else:
            target = Target(place.name, env=self.env)
            RemotePlace(target, name=place.name)
        return target

    def _get_driver_or_new(self, target, cls, *, name=None, activate=True):
        """
        Helper function trying to get an active driver. If no such driver
        exists, instanciates a new driver.
        Driver instanciation works only for drivers without special kwargs.

        Arguments:
        target -- target to operate on
        cls -- driver-class to retrieve active or instanciate new driver from
        name -- optional name to use as a filter
        activate -- activate the driver (default True)
        """
        try:
            return target.get_driver(cls, name=name, activate=activate)
        except NoDriverFoundError:
            if isinstance(cls, str):
                cls = target_factory.class_from_string(cls)

            if name is not None:
                # set name in binding map for unique bindings
                try:
                    [unique_binding_key] = cls.bindings
                    target.set_binding_map({unique_binding_key: name})
                except ValueError:
                    raise NotImplementedError("Multiple bindings not implemented for named resources")

            drv = cls(target, name=name)
            if activate:
                target.activate(drv)
            return drv

    def _get_power_driver(self, target, name=None):
        from ..resource.power import NetworkPowerPort, PDUDaemonPort
        from ..resource.remote import NetworkUSBPowerPort, NetworkSiSPMPowerPort, NetworkSysfsGPIO
        from ..resource import TasmotaPowerPort, NetworkYKUSHPowerPort

        drv = None
        try:
            drv = target.get_driver("PowerProtocol", name=name)
        except NoDriverFoundError:
            for resource in target.resources:
                if name and resource.name != name:
                    continue
                if isinstance(resource, NetworkPowerPort):
                    drv = self._get_driver_or_new(target, "NetworkPowerDriver", name=name)
                elif isinstance(resource, NetworkUSBPowerPort):
                    drv = self._get_driver_or_new(target, "USBPowerDriver", name=name)
                elif isinstance(resource, NetworkSiSPMPowerPort):
                    drv = self._get_driver_or_new(target, "SiSPMPowerDriver", name=name)
                elif isinstance(resource, PDUDaemonPort):
                    drv = self._get_driver_or_new(target, "PDUDaemonDriver", name=name)
                elif isinstance(resource, TasmotaPowerPort):
                    drv = self._get_driver_or_new(target, "TasmotaPowerDriver", name=name)
                elif isinstance(resource, NetworkYKUSHPowerPort):
                    drv = self._get_driver_or_new(target, "YKUSHPowerDriver", name=name)
                elif isinstance(resource, NetworkSysfsGPIO):
                    self._get_driver_or_new(target, "GpioDigitalOutputDriver", name=name)
                    drv = self._get_driver_or_new(target, "DigitalOutputPowerDriver", name=name)
                if drv:
                    break

        if not drv:
            raise UserError("target has no compatible resource available")
        return drv

    def _power(self, place, target, action, name=None, delay=None):
        """Run a power action, return a message to show for "get"."""
        drv = self._get_power_driver(target, name)
        if delay is not None:
            drv.delay = delay
        res = getattr(drv, action)()
        if action == "get":
            return f"power{' ' + name if name else ''} for place {place.name} is {'on' if res else 'off'}"
        return None

    def power(self):
        place = self.get_acquired_place()
        target = self._get_target(place)
        msg = self._power(place, target, self.args.action, self.args.name, self.args.delay)
        if msg:
            print(msg)

    def digital_io(self):
        place = self.get_acquired_place()
        action = self.args.action
        name = self.args.name
        target = self._get_target(place)
        from ..resource import (
            ModbusTCPCoil,
            OneWirePIO,
            HttpDigitalOutput,
            WaveshareModbusTCPCoil,
            Eth008DigitalOutput,
        )
        from ..resource.remote import (
            NetworkDeditecRelais8,
            NetworkFTDIGPIO,
            NetworkHIDRelay,
            NetworkLXAIOBusPIO,
            NetworkSysfsGPIO,
        )

        drv = None
        try:
            if action == "get":
                drv = target.get_driver("DigitalInputProtocol", name=name)
            else:
                drv = target.get_driver("DigitalOutputProtocol", name=name)
        except NoDriverFoundError:
            for resource in target.resources:
                if name and resource.name != name:
                    continue
                if isinstance(resource, WaveshareModbusTCPCoil):
                    drv = self._get_driver_or_new(target, "WaveShareModbusCoilDriver", name=name)
                elif isinstance(resource, ModbusTCPCoil):
                    drv = self._get_driver_or_new(target, "ModbusCoilDriver", name=name)
                elif isinstance(resource, Eth008DigitalOutput):
                    drv = self._get_driver_or_new(target, "Eth008DigitalOutputDriver", name=name)
                elif isinstance(resource, OneWirePIO):
                    drv = self._get_driver_or_new(target, "OneWirePIODriver", name=name)
                elif isinstance(resource, HttpDigitalOutput):
                    drv = self._get_driver_or_new(target, "HttpDigitalOutputDriver", name=name)
                elif isinstance(resource, NetworkDeditecRelais8):
                    drv = self._get_driver_or_new(target, "DeditecRelaisDriver", name=name)
                elif isinstance(resource, NetworkSysfsGPIO):
                    drv = self._get_driver_or_new(target, "GpioDigitalOutputDriver", name=name)
                elif isinstance(resource, NetworkFTDIGPIO):
                    drv = self._get_driver_or_new(target, "FTDIGPIODriver", name=name)
                elif isinstance(resource, NetworkLXAIOBusPIO):
                    drv = self._get_driver_or_new(target, "LXAIOBusPIODriver", name=name)
                elif isinstance(resource, NetworkHIDRelay):
                    drv = self._get_driver_or_new(target, "HIDRelayDriver", name=name)
                if drv:
                    break

        if not drv:
            raise UserError("target has no compatible resource available")
        if action == "get":
            print(f"digital IO{' ' + name if name else ''} for place {place.name} is {'high' if drv.get() else 'low'}")
        elif action == "high":
            drv.set(True)
        elif action == "low":
            drv.set(False)

    async def _console(
        self, place, target, timeout, *, logfile=None, loop=False, listen_only=False, keep_prompt=False
    ):
        name = self.args.name
        from ..resource import NetworkSerialPort

        resource = target.get_resource(NetworkSerialPort, name=name, wait_avail=False)

        # async await resources
        timeout = Timeout(timeout)
        while True:
            target.update_resources()
            if resource.avail or (not loop and timeout.expired):
                break
            await asyncio.sleep(0.1)

        # use zero timeout to prevent blocking sleeps
        target.await_resources([resource], timeout=0.0)

        if not place.acquired:
            print("place released")
            return 255

        host, port = proxymanager.get_host_and_port(resource)

        # check for valid resources
        assert port is not None, "Port is not set"

        microcom_bin = shutil.which("microcom")

        if microcom_bin is not None:
            call = [microcom_bin, "-s", str(resource.speed), "-t", f"{host}:{port}"]

            if listen_only:
                call.append("--listenonly")

            if logfile:
                call.append(f"--logfile={logfile}")
        else:
            call = ["telnet", host, str(port)]

            self.logger.info("microcom not available, using telnet instead")

            if listen_only:
                self.logger.warning("--listenonly option not supported by telnet, ignoring")

            if logfile:
                self.logger.warning("--logfile option not supported by telnet, ignoring")

        print(f"connecting to {resource} calling {' '.join(call)}")
        if not listen_only and sys.stdin.isatty():
            print("press Ctrl-T (Ctrl and t, no Shift) for the labgrid command prompt (Tab lists commands, q leaves)")
            ctx = self._console_pty(place, target, call, keep_prompt=keep_prompt)
        else:
            ctx = contextlib.nullcontext((call, {}))
        with ctx as (call, spawn_kwargs):
            try:
                p = await asyncio.create_subprocess_exec(*call, **spawn_kwargs)
            except FileNotFoundError as e:
                raise ServerError(f"failed to execute remote console command: {e}")
            while p.returncode is None:
                try:
                    await asyncio.wait_for(p.wait(), 1.0)
                except asyncio.TimeoutError:
                    # subprocess is still running
                    pass

                try:
                    self._check_allowed(place)
                except UserError:
                    p.terminate()
                    try:
                        await asyncio.wait_for(p.wait(), 1.0)
                    except asyncio.TimeoutError:
                        # try harder
                        p.kill()
                        await asyncio.wait_for(p.wait(), 1.0)
                    raise
        if p.returncode:
            print("connection lost", file=sys.stderr)
        return p.returncode

    def _console_commands(self, place, target):
        """Return the labgrid-client commands available from the console
        command prompt, as {command: func}. func is called with the parsed
        arguments in a worker thread and may return a message to show."""
        return {
            "power": lambda args: self._power(place, target, args.action, args.name, args.delay),
        }

    @contextlib.contextmanager
    def _console_pty(self, place, target, call, keep_prompt=False):
        """Run the console program on a pty, forwarding the local terminal to it.

        Yields the command line and keyword arguments to start the console
        program with.

        Ctrl-T opens a prompt_toolkit command prompt for the commands from
        _console_commands(). Console output is held back while it is open.
        It closes after each command, unless keep_prompt is set.
        """
        from prompt_toolkit import PromptSession
        from prompt_toolkit.completion import NestedCompleter
        from prompt_toolkit.key_binding import KeyBindings

        if shutil.which(call[0]) is None:
            raise ServerError(f"failed to execute remote console command: {call[0]} not found")
        loop = asyncio.get_running_loop()
        stdin, stdout = sys.stdin.fileno(), sys.stdout.fileno()
        master, slave = os.openpty()
        os.set_blocking(master, False)
        commands = self._console_commands(place, target)
        # use the labgrid-client subcommand parsers, so that aliases, choices and
        # options match; argparse has no public API to access them
        parsers = {}
        completions = {"help": None, "q": None}
        for name, parser in get_parser()._subparsers._group_actions[0].choices.items():
            command = parser.prog.split()[-1]  # also for aliases
            if command not in commands:
                continue
            parser.prog = command
            parser.color = False  # Python 3.14 colours output on a tty, not the prompt's messages
            parsers[name] = parser
            choices = [c for a in parser._actions if not a.option_strings and a.choices for c in a.choices]
            completions[name] = dict.fromkeys(choices) or None

        # Ctrl-T Ctrl-T leaves the prompt and sends a literal Ctrl-T
        literal = object()
        bindings = KeyBindings()
        bindings.add("c-t")(lambda event: event.app.exit(result=literal))
        session = PromptSession(
            "labgrid> ", completer=NestedCompleter.from_nested_dict(completions), key_bindings=bindings
        )
        prompting = False
        prompt_task = None
        held = bytearray()
        held_limit = 1024 * 1024
        dropped = False
        busy = False

        def message(msg):
            msg = msg.rstrip("\n").replace("\n", "\r\n")
            return f"\r\n[labgrid] {msg}\r\n".encode()

        def show(msg):
            os.write(stdout, message(msg))

        def say(msg):
            """Like show(), but held back while the prompt is open, e.g. for a
            command started from an earlier prompt that finishes meanwhile"""
            if prompting:
                held.extend(message(msg))
            else:
                show(msg)

        def resize():
            fcntl.ioctl(master, termios.TIOCSWINSZ, fcntl.ioctl(stdin, termios.TIOCGWINSZ, b"\0" * 8))

        def leave_prompt():
            nonlocal prompting, dropped
            prompting = False
            # the target has stopped waiting for replies to terminal queries
            # sent while the prompt was open, late replies would end up as input
            os.write(stdout, TERMINAL_QUERIES.sub(b"", held))
            held.clear()
            if dropped:
                say("some console output was dropped while the prompt was open")
                dropped = False

        def command_done(name, fut, say):
            nonlocal busy
            busy = False
            if fut.exception():
                say(f"{name} failed: {fut.exception()}")
            else:
                say(fut.result() or f"{name} done")

        def run_command(line, say):
            """Run a command line, return the future of a started command"""
            nonlocal busy
            try:
                words = shlex.split(line)
            except ValueError as e:
                say(str(e))
                return
            if words in ([], ["q"]):
                return
            if words == ["help"]:
                lines = []
                for parser in dict.fromkeys(parsers.values()):
                    aliases = [name for name, p in parsers.items() if p is parser and name != parser.prog]
                    lines.append(parser.format_usage().strip())
                    if aliases:
                        lines.append(f"  (short: {', '.join(aliases)})")
                lines.append("use <command> -h for details, q leaves the prompt")
                say("\n".join(lines))
                return
            parser = parsers.get(words[0])
            if parser is None:
                say(f"unknown command '{words[0]}', press Tab to list commands")
                return
            if busy:
                say("another command is still running")
                return
            # argparse prints usage, errors and -h output, then exits
            out = io.StringIO()
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    args = parser.parse_args(words[1:])
            except SystemExit:
                say(out.getvalue())
                return
            line = " ".join(words)
            busy = True
            say(f"{line}...")
            # commands may block (e.g. the power cycle delay), keep the console running meanwhile
            fut = loop.run_in_executor(None, commands[parser.prog], args)
            fut.add_done_callback(lambda f: command_done(line, f, say))
            return fut

        async def run_prompt():
            nonlocal prompt_task
            os.write(stdout, b"\r\n")
            try:
                while True:
                    # prompt_toolkit reads the terminal itself and expects it
                    # in its normal mode while the prompt is open
                    termios.tcsetattr(stdin, termios.TCSADRAIN, old_attrs)
                    try:
                        line = await session.prompt_async()
                    except (KeyboardInterrupt, EOFError):
                        line = "q"
                    if not keep_prompt or line is literal or line.strip() == "q":
                        break
                    # raw again while the command runs, so that Ctrl-C does
                    # not interrupt labgrid-client; keys typed meanwhile are
                    # read by the next prompt
                    tty.setraw(stdin)
                    fut = run_command(line, show)
                    if fut:
                        await asyncio.wait([fut])
            finally:
                # not when cancelled since the console has ended
                if prompt_task:
                    tty.setraw(stdin)
                    loop.add_reader(stdin, from_stdin)
                    leave_prompt()
            prompt_task = None
            if line is literal:
                os.write(master, b"\x14")
            else:
                run_command(line, say)

        def from_stdin():
            nonlocal prompting, prompt_task
            data = os.read(stdin, 1024)
            if not data:
                loop.remove_reader(stdin)
                return
            data, ctrl_t, rest = data.partition(b"\x14")
            if data:
                os.write(master, data)
            if not ctrl_t:
                return
            if rest.startswith(b"\x14"):
                # Ctrl-T Ctrl-T read in one go
                os.write(master, b"\x14" + rest[1:])
                return
            # Any further input in this read is dropped, as prompt_toolkit reads
            # the terminal itself. Typing is slow enough for that not to matter.
            prompting = True
            loop.remove_reader(stdin)
            prompt_task = loop.create_task(run_prompt())

        def from_master():
            nonlocal dropped
            try:
                data = os.read(master, 4096)
            except (BlockingIOError, OSError):
                data = b""
            if not data:
                loop.remove_reader(master)
                return
            if prompting:
                dropped |= len(held) + len(data) > held_limit
                held.extend(data[: held_limit - len(held)])
                return
            os.write(stdout, data)

        old_attrs = termios.tcgetattr(stdin)
        try:
            resize()
            tty.setraw(stdin)
            loop.add_signal_handler(signal.SIGWINCH, resize)
            loop.add_reader(stdin, from_stdin)
            loop.add_reader(master, from_master)
            # Make the pty the controlling terminal of the console program, so
            # it delivers signals and SIGWINCH. This is done by a python shim
            # instead of a preexec_fn, which would force a fork() that runs
            # gRPC's fork handlers and makes it log warnings.
            set_ctty = (
                "import fcntl, os, sys, termios; "
                "fcntl.ioctl(0, termios.TIOCSCTTY, 0); "
                "os.execvp(sys.argv[1], sys.argv[1:])"
            )
            yield (
                [sys.executable, "-I", "-c", set_ctty, *call],
                {
                    "stdin": slave,
                    "stdout": slave,
                    "stderr": slave,
                    "start_new_session": True,
                },
            )
        finally:
            loop.remove_reader(stdin)
            if prompt_task:
                prompt_task, task = None, prompt_task
                task.cancel()
            if prompting:
                leave_prompt()
            from_master()  # flush the console program's last output
            loop.remove_reader(master)
            loop.remove_signal_handler(signal.SIGWINCH)
            termios.tcsetattr(stdin, termios.TCSAFLUSH, old_attrs)
            os.close(slave)
            os.close(master)

    async def console(self, place, target):
        while True:
            res = await self._console(
                place,
                target,
                10.0,
                logfile=self.args.logfile,
                loop=self.args.loop,
                listen_only=self.args.listenonly,
                keep_prompt=self.args.keep_prompt,
            )
            # place released
            if res == 255:
                break
            if not self.args.loop:
                if res:
                    raise InteractiveCommandError("microcom error", res)
                break
            await asyncio.sleep(1.0)

    console.needs_target = True

    def dfu(self):
        place = self.get_acquired_place()
        target = self._get_target(place)
        name = self.args.name
        if self.args.action == "download" and not self.args.filename:
            raise UserError("not enough arguments for dfu download")
        drv = self._get_driver_or_new(target, "DFUDriver", activate=False, name=name)
        drv.dfu.timeout = self.args.wait
        target.activate(drv)

        if self.args.action == "download":
            drv.download(self.args.altsetting, os.path.abspath(self.args.filename))
        if self.args.action == "detach":
            drv.detach(self.args.altsetting)
        if self.args.action == "list":
            drv.list()

    def fastboot(self):
        place = self.get_acquired_place()
        args = self.args.fastboot_args
        target = self._get_target(place)
        name = self.args.name

        drv = self._get_driver_or_new(target, "AndroidFastbootDriver", activate=False, name=name)
        drv.fastboot.timeout = self.args.wait
        target.activate(drv)

        try:
            action = args[0]
            if action == "flash":
                drv.flash(args[1], os.path.abspath(args[2]))
            elif action == "boot":
                args[1:] = map(os.path.abspath, args[1:])
                drv.boot(args[1])
            elif action == "oem" and args[1] == "exec":
                drv.run(" ".join(args[2:]))
            else:
                drv(*args)
        except IndexError:
            raise UserError("not enough arguments for fastboot action")
        except subprocess.CalledProcessError as e:
            raise UserError(str(e))

    def flashscript(self):
        place = self.get_acquired_place()
        target = self._get_target(place)
        name = self.args.name

        drv = self._get_driver_or_new(target, "FlashScriptDriver", name=name)
        drv.flash(script=self.args.script, args=self.args.script_args)

    def bootstrap(self):
        place = self.get_acquired_place()
        target = self._get_target(place)
        name = self.args.name
        from ..resource.remote import (
            NetworkMXSUSBLoader,
            NetworkIMXUSBLoader,
            NetworkRKUSBLoader,
            NetworkSunxiUSBLoader,
            NetworkAlteraUSBBlaster,
        )
        from ..driver import OpenOCDDriver

        drv = None
        try:
            drv = target.get_driver("BootstrapProtocol", name=name)
        except NoDriverFoundError:
            for resource in target.resources:
                if name and resource.name != name:
                    continue
                if isinstance(resource, NetworkIMXUSBLoader):
                    drv = self._get_driver_or_new(target, "IMXUSBDriver", activate=False, name=name)
                    drv.loader.timeout = self.args.wait
                elif isinstance(resource, NetworkMXSUSBLoader):
                    drv = self._get_driver_or_new(target, "MXSUSBDriver", activate=False, name=name)
                    drv.loader.timeout = self.args.wait
                elif isinstance(resource, NetworkAlteraUSBBlaster):
                    args = dict(arg.split("=", 1) for arg in self.args.bootstrap_args)
                    try:
                        drv = target.get_driver("OpenOCDDriver", activate=False, name=name)
                    except NoDriverFoundError:
                        drv = OpenOCDDriver(target, name=name, **args)
                    drv.interface.timeout = self.args.wait
                elif isinstance(resource, NetworkRKUSBLoader):
                    drv = self._get_driver_or_new(target, "RKUSBDriver", activate=False, name=name)
                    drv.loader.timeout = self.args.wait
                elif isinstance(resource, NetworkSunxiUSBLoader):
                    drv = self._get_driver_or_new(target, "SunxiUSBDriver", activate=False, name=name)
                    drv.loader.timeout = self.args.wait
                if drv:
                    break

        if not drv:
            raise UserError("target has no compatible resource available")
        target.activate(drv)
        drv.load(self.args.filename)

    def sd_mux(self):
        place = self.get_acquired_place()
        action = self.args.action
        target = self._get_target(place)
        name = self.args.name
        from ..resource.remote import NetworkUSBSDMuxDevice, NetworkUSBSDWireDevice, NetworkUSBSDWire3Device

        drv = None
        for resource in target.resources:
            if name and resource.name != name:
                continue
            if isinstance(resource, NetworkUSBSDMuxDevice):
                drv = self._get_driver_or_new(target, "USBSDMuxDriver", name=name)
            elif isinstance(resource, NetworkUSBSDWireDevice):
                drv = self._get_driver_or_new(target, "USBSDWireDriver", name=name)
            elif isinstance(resource, NetworkUSBSDWire3Device):
                drv = self._get_driver_or_new(target, "USBSDWire3Driver", name=name)
            if drv:
                break

        if not drv:
            raise UserError("target has no compatible resource available")
        if action == "get":
            print(drv.get_mode())
        else:
            try:
                drv.set_mode(action)
            except ExecutionError as e:
                raise UserError(str(e))

    def usb_mux(self):
        place = self.get_acquired_place()
        name = self.args.name
        links = self.args.links
        if links == "off":
            links = []
        elif links == "host-dut+host-device":
            links = ["host-dut", "host-device"]
        else:
            links = [links]
        target = self._get_target(place)
        from ..resource.remote import NetworkLXAUSBMux

        drv = None
        for resource in target.resources:
            if name and resource.name != name:
                continue
            if isinstance(resource, NetworkLXAUSBMux):
                drv = self._get_driver_or_new(target, "LXAUSBMuxDriver", name=name)
                break

        if not drv:
            raise UserError("target has no compatible resource available")
        drv.set_links(links)

    def _get_ip(self, place):
        target = self._get_target(place)
        try:
            resource = target.get_resource("EthernetPort")
        except NoResourceFoundError:
            resource = target.get_resource("NetworkService")
            return resource.address

        matches = []
        for details in resource.extra.get("macs").values():
            ips = details.get("ips", [])
            if not ips:
                continue
            matches.append((details["timestamp"], ips))
        matches.sort()
        newest = matches[-1][1]
        if len(ips) > 1:
            print(f"multiple IPs found: {ips}", file=sys.stderr)
            return None
        return newest[0]

    def _get_ssh(self):
        place = self.get_acquired_place()
        target = self._get_target(place)

        try:
            drv = target.get_driver("SSHDriver", name=self.args.name)
            return drv
        except NoDriverFoundError:
            from ..resource import NetworkService

            try:
                resource = target.get_resource(NetworkService, name=self.args.name)
            except NoResourceFoundError:
                ip = self._get_ip(place)
                if not ip:
                    return
                resource = NetworkService(target, name=None, address=str(ip))

            drv = self._get_driver_or_new(target, "SSHDriver", name=resource.name)
            return drv

    def _get_port_forward(self):
        place = self.get_acquired_place()
        target = self._get_target(place)

        try:
            return target.get_driver("PortForwardProtocol", name=self.args.name)
        except NoDriverFoundError as e:
            if e.found:
                raise
            if self.env:
                self.logger.warning(
                    "no PortForwardProtocol driver found in configuration file, falling back to implicit SSH port forwarding"
                )
            return self._get_ssh()

    def ssh(self):
        drv = self._get_ssh()

        res = drv.interact(self.args.leftover)
        if res:
            raise InteractiveCommandError("ssh error", res)

    def scp(self):
        drv = self._get_ssh()

        res = drv.scp(src=self.args.src, dst=self.args.dst)
        if res:
            raise InteractiveCommandError("scp error", res)

    def rsync(self):
        drv = self._get_ssh()

        res = drv.rsync(src=self.args.src, dst=self.args.dst, extra=self.args.leftover)
        if res:
            raise InteractiveCommandError("rsync error", res)

    def sshfs(self):
        drv = self._get_ssh()

        drv.sshfs(path=self.args.path, mountpoint=self.args.mountpoint)

    def forward(self):
        if not self.args.local and not self.args.remote:
            print("Nothing to forward", file=sys.stderr)
            return

        drv = self._get_port_forward()

        with contextlib.ExitStack() as stack:
            for local, remote in self.args.local:
                localport = stack.enter_context(drv.local_forward(remote, local_port=local or 0))
                print(f"Forwarding local port {localport:d} to remote port {remote:d}")

            for local, remote in self.args.remote:
                allocated = stack.enter_context(drv.remote_forward(local, remote_port=remote))
                print(f"Forwarding remote port {allocated:d} to local port {local:d}")

            try:
                print("Waiting for CTRL+C...")
                while True:
                    signal.pause()
            except KeyboardInterrupt:
                print("Exiting...")

    def telnet(self):
        place = self.get_acquired_place()
        ip = self._get_ip(place)
        if not ip:
            return
        args = ["telnet", str(ip)]
        res = subprocess.call(args)
        if res:
            raise InteractiveCommandError("telnet error", res)

    def video(self):
        place = self.get_acquired_place()
        quality = self.args.quality
        fps = self.args.fps
        controls = self.args.controls
        target = self._get_target(place)
        name = self.args.name
        from ..resource.httpvideostream import HTTPVideoStream
        from ..resource.udev import USBVideo
        from ..resource.remote import NetworkUSBVideo

        drv = None
        try:
            drv = target.get_driver("VideoProtocol", name=name)
        except NoDriverFoundError:
            for resource in target.resources:
                if name and resource.name != name:
                    continue
                if isinstance(resource, (USBVideo, NetworkUSBVideo)):
                    drv = self._get_driver_or_new(target, "USBVideoDriver", name=name)
                elif isinstance(resource, HTTPVideoStream):
                    drv = self._get_driver_or_new(target, "HTTPVideoDriver", name=name)
                if drv:
                    break
        if not drv:
            raise UserError("target has no compatible resource available")

        if quality == "list":
            default, variants = drv.get_qualities()
            for name, caps in variants:
                mark = "*" if default == name else " "
                print(f"{mark} {name:<10s} {caps:s}")
        else:
            res = drv.stream(quality, controls=controls, fps=fps)
            if res:
                raise InteractiveCommandError("gst-launch-1.0 error", res)

    def audio(self):
        place = self.get_acquired_place()
        target = self._get_target(place)
        name = self.args.name
        drv = self._get_driver_or_new(target, "USBAudioInputDriver", name=name)
        res = drv.play()
        if res:
            raise InteractiveCommandError("gst-launch-1.0 error", res)

    def netns(self):
        place = self.get_acquired_place()
        with self._get_target(place) as target:
            name = self.args.name
            drv = self._get_driver_or_new(target, "RawNetworkInterfaceDriver", name=name)
            with drv.setup_netns(self.args.mac_address) as ns:
                for a in self.args.address:
                    ns.run(["ip", "addr", "add", str(a), "dev", ns.intf], check=True)

                if self.args.nsenter:
                    with open(self.args.nsenter, "w") as wrapper:
                        wrapper.write(
                            "\n".join(
                                [
                                    "#!/usr/bin/sh",
                                    " ".join(ns.prefix) + ' "$@"',
                                    "",
                                ]
                            )
                        )
                        os.fchmod(wrapper.fileno(), 0o755)
                    print(f"Use {self.args.nsenter} to enter the namespace")

                cmd = self.args.cmd
                if not cmd:
                    # Same behavior as nsenter with no command
                    cmd = os.environ.get("SHELL", "/bin/sh")

                p = ns.run(cmd)
                if p.returncode != 0:
                    raise InteractiveCommandError("netns command error", p.returncode)

    def _get_tmc(self):
        place = self.get_acquired_place()
        target = self._get_target(place)
        name = self.args.name

        return self._get_driver_or_new(target, "USBTMCDriver", name=name)

    def tmc_command(self):
        drv = self._get_tmc()
        command = " ".join(self.args.command)
        if not command:
            raise UserError("no command given")
        if "?" in command:
            result = drv.query(command)
            print(result)
        else:
            drv.command(command)

    def tmc_query(self):
        drv = self._get_tmc()
        query = " ".join(self.args.query)
        if not query:
            raise UserError("no query given")
        result = drv.query(query)
        print(result)

    def tmc_screen(self):
        drv = self._get_tmc()
        action = self.args.action
        if action in ["show", "save"]:
            extension, data = drv.get_screenshot()
            filename = "tmc-screen_{0:%Y-%m-%d}_{0:%H:%M:%S}.{1}".format(datetime.now(), extension)
            with open(filename, "wb") as f:
                f.write(data)
            print(f"Saved as {filename}")
            if action == "show":
                subprocess.call(["xdg-open", filename])

    def tmc_channel(self):
        drv = self._get_tmc()
        channel = self.args.channel
        action = self.args.action
        if action == "info":
            data = drv.get_channel_info(channel)
        elif action == "values":
            data = drv.get_channel_values(channel)
        else:
            raise ValueError(f"unknown action {action}")

        for k, v in sorted(data.items()):
            print(f"{k:<16s} {str(v):<10s}")

    def write_files(self):
        place = self.get_acquired_place()
        target = self._get_target(place)
        name = self.args.name
        drv = self._get_driver_or_new(target, "USBStorageDriver", activate=False, name=name)
        drv.storage.timeout = self.args.wait
        target.activate(drv)

        try:
            if self.args.partition == 0:
                self.args.partition = None

            if self.args.rename:
                if len(self.args.SOURCE) != 2:
                    self.args.parser.error("the following arguments are required: SOURCE DEST")

                drv.write_files(
                    [self.args.SOURCE[0]], self.args.SOURCE[1], self.args.partition, target_is_directory=False
                )
            else:
                drv.write_files(
                    self.args.SOURCE, self.args.target_directory, self.args.partition, target_is_directory=True
                )
        except subprocess.CalledProcessError as e:
            raise UserError(f"could not copy files to network usb storage: {e}")
        except FileNotFoundError as e:
            raise UserError(e)

    def write_image(self):
        place = self.get_acquired_place()
        target = self._get_target(place)
        name = self.args.name
        drv = self._get_driver_or_new(target, "USBStorageDriver", activate=False, name=name)
        drv.storage.timeout = self.args.wait
        target.activate(drv)

        try:
            drv.write_image(
                self.args.filename,
                partition=self.args.partition,
                skip=self.args.skip,
                seek=self.args.seek,
                mode=self.args.write_mode,
            )
        except subprocess.CalledProcessError as e:
            raise UserError(f"could not write image to network usb storage: {e}")
        except FileNotFoundError as e:
            raise UserError(e)

    async def create_reservation(self):
        prio = self.args.prio

        fltr = {}
        for pair in self.args.filters:
            try:
                k, v = pair.split("=")
            except ValueError:
                raise UserError(f"'{pair}' is not a valid filter (must contain a '=')")
            if not TAG_KEY.match(k):
                raise UserError(f"Key '{k}' in filter '{pair}' is invalid")
            if not TAG_VAL.match(v):
                raise UserError(f"Value '{v}' in filter '{pair}' is invalid")
            fltr[k] = v

        fltrs = {
            "main": labgrid_coordinator_pb2.Reservation.Filter(filter=fltr),
        }

        request = labgrid_coordinator_pb2.CreateReservationRequest(filters=fltrs, prio=prio)

        try:
            response: labgrid_coordinator_pb2.CreateReservationResponse = await self.stub.CreateReservation(request)
        except grpc.aio.AioRpcError as e:
            raise ServerError(e.details())

        res = Reservation.from_pb2(response.reservation)
        if self.args.shell:
            print(f"export LG_RESERVATION={res.id}")
            # TODO: remove the deprecated LG_TOKEN export after one release.
            print(f"export LG_TOKEN={res.id}")
        else:
            print(f"Reservation '{res.id}':")
            res.show(level=1)
        if self.args.wait:
            if not self.args.shell:
                print("Waiting for allocation...")
            await self._wait_reservation(res.id, verbose=False)

    async def cancel_reservation(self):
        reservation_id: str = self.args.reservation_id

        request = labgrid_coordinator_pb2.CancelReservationRequest(token=reservation_id)

        try:
            await self.stub.CancelReservation(request)
        except grpc.aio.AioRpcError as e:
            raise ServerError(e.details())

    async def _wait_reservation(self, reservation_id: str, verbose=True):
        while True:
            request = labgrid_coordinator_pb2.RefreshReservationRequest(reservation_id=reservation_id)

            try:
                response = await self._call_with_fallback(
                    self.stub.RefreshReservation,
                    request,
                    self.stub.PollReservation,
                    labgrid_coordinator_pb2.PollReservationRequest(token=reservation_id),
                )
            except grpc.aio.AioRpcError as e:
                raise ServerError(e.details())

            res = Reservation.from_pb2(response.reservation)
            if verbose:
                res.show()
            if res.state is ReservationState.waiting:
                await asyncio.sleep(1.0)
            else:
                break

    async def wait_reservation(self):
        reservation_id = self.args.reservation_id
        await self._wait_reservation(reservation_id)

    async def print_reservations(self):
        request = labgrid_coordinator_pb2.ListReservationsRequest()

        try:
            response = await self._call_with_fallback(
                self.stub.ListReservations,
                request,
                self.stub.GetReservations,
                labgrid_coordinator_pb2.GetReservationsRequest(),
            )
            reservations = [Reservation.from_pb2(x) for x in response.reservations]
        except grpc.aio.AioRpcError as e:
            raise ServerError(e.details())

        for res in sorted(reservations, key=lambda x: (-x.prio, x.created)):
            print(f"Reservation '{res.id}':")
            res.show(level=1)

    async def export(self, place, target):
        exported = target.export()
        exported["LG__CLIENT_PID"] = str(os.getpid())
        if self.args.format is ExportFormat.SHELL:
            lines = []
            for k, v in sorted(exported.items()):
                lines.append(f"{k}={shlex.quote(v)}")
            data = "\n".join(lines)
        elif self.args.format is ExportFormat.SHELL_EXPORT:
            lines = []
            for k, v in sorted(exported.items()):
                lines.append(f"export {k}={shlex.quote(v)}")
            data = "\n".join(lines) + "\n"
        elif self.args.format is ExportFormat.JSON:
            data = json.dumps(exported)
        else:
            raise NotImplementedError(f"unsupported format {self.args.format}")

        if self.args.filename == "-":
            sys.stdout.write(data)
        else:
            atomic_replace(self.args.filename, data.encode())
            print(f"Exported to {self.args.filename}", file=sys.stderr)
        try:
            print("Waiting for CTRL+C or SIGTERM...", file=sys.stderr)
            while True:
                await asyncio.sleep(1.0)
        except GeneratorExit:
            print("Exiting...\n", file=sys.stderr)

    export.needs_target = True

    def print_version(self):
        print(labgrid_version())

    def adb(self):
        place = self.get_acquired_place()
        target = self._get_target(place)
        name = self.args.name
        adb_cmd = ["adb"]

        from ..resource.adb import RemoteUSBADBDevice, NetworkADBDevice

        for resource in target.resources:
            if name and resource.name != name:
                continue
            if isinstance(resource, RemoteUSBADBDevice):
                host, port = proxymanager.get_host_and_port(resource)
                adb_cmd = ["adb", "-H", host, "-P", str(port), "-s", resource.serialno]
                break
            elif isinstance(resource, NetworkADBDevice):
                host, port = proxymanager.get_host_and_port(resource)
                # ADB does not automatically remove a network device from its
                # devices list when the connection is broken by the remote, so the
                # adb connection may have gone "stale", resulting in adb blocking
                # indefinitely when making calls to the device. To avoid this,
                # always disconnect first.
                subprocess.run(
                    ["adb", "disconnect", f"{host}:{str(port)}"], stderr=subprocess.DEVNULL, timeout=10, check=True
                )
                subprocess.run(
                    ["adb", "connect", f"{host}:{str(port)}"], stdout=subprocess.DEVNULL, timeout=10, check=True
                )  # Connect adb client to TCP adb device
                adb_cmd = ["adb", "-s", f"{host}:{str(port)}"]
                break

        adb_cmd += self.args.leftover
        subprocess.run(adb_cmd, check=True)

    def scrcpy(self):
        place = self.get_acquired_place()
        target = self._get_target(place)
        name = self.args.name
        scrcpy_cmd = ["scrcpy"]
        env_var = os.environ.copy()

        from ..resource.adb import RemoteUSBADBDevice, NetworkADBDevice

        for resource in target.resources:
            if name and resource.name != name:
                continue
            if isinstance(resource, RemoteUSBADBDevice):
                host, adb_port = proxymanager.get_host_and_port(resource)
                ip_addr = gethostbyname(host)
                env_var["ADB_SERVER_SOCKET"] = f"tcp:{ip_addr}:{adb_port}"

                # Find a free port on the exporter machine
                command = resource.wrap_command(
                    [
                        "python3",
                        "-c",
                        "import socket;"
                        "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM); s.bind(("
                        "'', 0));"
                        "addr = s.getsockname();"
                        "print(addr[1]);"
                        "s.close()",
                    ]
                )
                scrcpy_port = subprocess.check_output(command, text=True).strip()

                scrcpy_cmd = [
                    "scrcpy",
                    "--port",
                    scrcpy_port,
                    "-s",
                    resource.serialno,
                ]

                # If a proxy is required, we need to setup a ssh port forward for the port
                # (27183) scrcpy will use to send data along side the adb port
                if resource.extra.get("proxy_required") or self.args.proxy:
                    proxy = resource.extra.get("proxy")
                    scrcpy_cmd.append(f"--tunnel-host={ip_addr}")
                    scrcpy_cmd.append(f"--tunnel-port={sshmanager.request_forward(proxy, host, int(scrcpy_port))}")
                break

            elif isinstance(resource, NetworkADBDevice):
                host, port = proxymanager.get_host_and_port(resource)
                # ADB does not automatically remove a network device from its
                # devices list when the connection is broken by the remote, so the
                # adb connection may have gone "stale", resulting in adb blocking
                # indefinitely when making calls to the device. To avoid this,
                # always disconnect first.
                subprocess.run(
                    ["adb", "disconnect", f"{host}:{str(port)}"], stderr=subprocess.DEVNULL, timeout=10, check=True
                )
                scrcpy_cmd = ["scrcpy", f"--tcpip={host}:{str(port)}"]
                break

        scrcpy_cmd += self.args.leftover
        subprocess.run(scrcpy_cmd, env=env_var, check=True)

    @staticmethod
    def check_remote_place_config(remote_place_config_yaml):
        """Checks a remote place config for errors."""
        with warnings.catch_warnings():
            # turn UserWarnings (e.g. emitted for unsupported attributes or duplicate YAML keys) into exceptions
            warnings.simplefilter("error", UserWarning)

            config = load(remote_place_config_yaml) or {}

            if "RemotePlace" in target_factory.normalize_config(config)[0]:
                raise ValueError("RemotePlace not allowed in remote place config")

            # instantiate resources and drivers without a target and bindings (the config may be incomplete as
            # drivers may bind to resources provided by the coordinator)
            target_factory.make_resources_from_config(None, config.get("resources", {}))
            target_factory.make_drivers_from_config(None, config.get("drivers", {}))

    async def edit_remote_place_config(self):
        """Edits the remote place config of an idle place in $EDITOR and stores it in the coordinator."""
        place = self.get_idle_place()
        editor = os.environ.get("EDITOR", "vi")
        # remember last place change to be sent along with the new config for optimistic locking
        changed = place.changed

        with tempfile.TemporaryDirectory() as tmpdir:
            # write current remote place config to temporary file
            path = pathlib.Path(tmpdir, "remote-place-config.yaml")
            path.write_text(place.remote_place_config or "")

            while True:
                # open editor
                subprocess.run(shlex.split(editor) + [str(path)], check=True)
                new_remote_place_config = path.read_text()

                try:
                    self.check_remote_place_config(new_remote_place_config)
                except Exception as e:
                    # let the user decide how to proceed on errors during the check
                    if self.args.debug:
                        traceback.print_exc(file=sys.stderr)
                    else:
                        print(f"Error: {e}", file=sys.stderr)
                    while (
                        key := input("Save anyway? [y]es, [N]o and reopen editor, [q]uit without saving ").lower()
                    ) not in ("", "y", "n", "q"):
                        pass
                    if key == "q":
                        return
                    if key != "y":
                        # start over again
                        continue

                # the coordinator rejects the request if the place was changed since we fetched it
                request = labgrid_coordinator_pb2.SetPlaceRemotePlaceConfigRequest(
                    placename=place.name, changed=changed, remote_place_config=new_remote_place_config
                )
                try:
                    await self.stub.SetPlaceRemotePlaceConfig(request)
                except grpc.aio.AioRpcError as e:
                    if self.args.debug:
                        traceback.print_exc(file=sys.stderr)
                    else:
                        print(f"Coordinator Error: {e.debug_error_string()}", file=sys.stderr)
                    # reopening the editor lets the user keep the config (e.g. copy it elsewhere) before starting over
                    while (key := input("Reopen editor? [Y]es, [n]o ").lower()) not in ("", "y", "n"):
                        pass
                    if key == "n":
                        return
                    continue

                await self.sync_with_coordinator()
                return


def start_session(
    address: str,
    *,
    extra: Dict[str, Any] = None,
    credentials: grpc.ChannelCredentials = None,
    debug: bool = False,
    loop: "asyncio.AbstractEventLoop | None" = None,
):
    """
    Starts a ClientSession.

    Args:
        address: coordinator address as HOST[:PORT], PORT defaults to 20408
        extra: additional kwargs for ClientSession
        credentials: optional gRPC channel credentials; when None, use an
              insecure channel
        debug: set debug mode of the event loop
        loop: explicit event loop to use (otherwise a previously stashed loop,
              if retrievable the current thread's loop or a new loop is used)
    """
    loop = ensure_event_loop(loop)

    if extra is None:
        extra = {}

    if debug:
        loop.set_debug(True)

    address = proxymanager.get_grpc_address(address, default_port=20408)

    session = ClientSession(address, loop, credentials=credentials, **extra)
    loop.run_until_complete(session.start())
    return session


def find_role_by_place(config, place):
    for role, role_config in config.items():
        resources, _ = target_factory.normalize_config(role_config)
        remote_places = resources.get("RemotePlace", {})
        remote_place = remote_places.get(place)
        if remote_place:
            return role
    return None


def find_any_role_with_place(config):
    for role, role_config in config.items():
        resources, _ = target_factory.normalize_config(role_config)
        remote_places = resources.get("RemotePlace", {})
        for place in remote_places:
            return (role, place)
    return None, None


class LocalPort(argparse.Action):
    def __init__(self, option_strings, dest, nargs=None, **kwargs):
        if nargs is not None:
            raise ValueError("nargs not allowed")
        super().__init__(option_strings, dest, nargs=None, default=[], **kwargs)

    def __call__(self, parser, namespace, value, option_string):
        if ":" in value:
            (local, remote) = value.split(":")
            local = int(local)
            remote = int(remote)
        else:
            local = None
            remote = int(value)

        v = getattr(namespace, self.dest, [])
        v.append((local, remote))
        setattr(namespace, self.dest, v)


class RemotePort(argparse.Action):
    def __init__(self, option_strings, dest, nargs=None, **kwargs):
        if nargs is not None:
            raise ValueError("nargs not allowed")
        super().__init__(option_strings, dest, nargs=None, default=[], **kwargs)

    def __call__(self, parser, namespace, value, option_string):
        (remote, local) = value.split(":")
        remote = int(remote)
        local = int(local)

        v = getattr(namespace, self.dest, [])
        v.append((local, remote))
        setattr(namespace, self.dest, v)


class ExportFormat(enum.Enum):
    SHELL = "shell"
    SHELL_EXPORT = "shell-export"
    JSON = "json"

    def __str__(self):
        return self.value


class AutoProgramArgumentParser(argparse.ArgumentParser):
    """Works around sphinxcontrib.autoprogram shortcomings."""

    class _ActionWrapper:
        """
        Wraps argparse's special private action object registered for "parsers", see:
        https://docs.python.org/3.14/library/argparse.html#argparse.ArgumentParser.add_subparsers
        https://docs.python.org/3.13/library/argparse.html#argparse.ArgumentParser.register
        """

        def __init__(self, action):
            self.action = action

        def add_parser(self, name, **kwargs):
            # aliases are not supported by autoprogram, they lead to duplicate entries, so
            # show them as "command subcommand|alias --option" instead
            aliases = kwargs.pop("aliases", [])
            if aliases:
                name = "|".join([name] + list(aliases))

            # "help" text is ignored by autoprogram, move to "description" instead
            if "description" not in kwargs and "help" in kwargs:
                kwargs["description"] = kwargs.pop("help")

            # add_parser() is the only part of the action object that's not an implementation detail
            return self.action.add_parser(name, **kwargs)

    def __init__(self, *args, **kwargs):
        # print help texts in fixed width
        os.environ["COLUMNS"] = "80"

        # hide --help, -h
        kwargs.setdefault("add_help", False)

        super().__init__(*args, **kwargs)

    def add_subparsers(self, **kwargs):
        action = super().add_subparsers(**kwargs)
        return self._ActionWrapper(action)

    def add_argument(self, *args, **kwargs):
        # do not show ranges
        if isinstance(kwargs.get("choices"), range):
            del kwargs["choices"]

        return super().add_argument(*args, **kwargs)


def get_parser(auto_doc_mode=False) -> "argparse.ArgumentParser | AutoProgramArgumentParser":
    # use custom parser for sphinxcontrib.autoprogram
    parser = AutoProgramArgumentParser() if auto_doc_mode else argparse.ArgumentParser()

    parser.add_argument(
        "-x",
        "--coordinator",
        metavar="ADDRESS",
        type=str,
        help="coordinator HOST[:PORT] (default: value from env variable LG_COORDINATOR, otherwise 127.0.0.1:20408)",
    )
    parser.add_argument(
        "--tls",
        action="store_true",
        default=os.environ.get("LG_COORDINATOR_TLS", "").strip().lower() in {"1", "true"},
        help="enable TLS gRPC channel (default: enabled if env variable LG_COORDINATOR_TLS is 'true' or '1')",
    )
    parser.add_argument(
        "--cacert",
        type=pathlib.PurePath,
        help="path to CA certificate or CA bundle for verifying the coordinator (in PEM format)",
    )
    parser.add_argument(
        "-c",
        "--config",
        type=str,
        help="env config file (default: value from env variable LG_ENV)",
    )
    parser.add_argument("-p", "--place", type=str, help="place name/alias (default: value from env variable LG_PLACE)")
    parser.add_argument(
        "-s",
        "--state",
        type=str,
        help="strategy state to switch into before command (default: value from env variable LG_STATE)",
    )
    parser.add_argument(
        "-i",
        "--initial-state",
        type=str,
        help="strategy state to force into before switching to desired state",
    )
    parser.add_argument(
        "-d",
        "--debug",
        action="store_true",
        default=False,
        help="enable debug mode (show python tracebacks and debug log messages)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="increase verbosity: -v for info messages, -vv also for console output, -vvv for debug messages",
    )
    parser.add_argument("-P", "--proxy", type=str, help="proxy connections via given ssh host")
    parser.set_defaults(needs_resources=True)
    subparsers = parser.add_subparsers(
        dest="command",
        title="available subcommands",
        metavar="COMMAND",
    )

    # if the argparse object is to be used for manpage generation, hide some subcommands
    if not auto_doc_mode:
        subparser = subparsers.add_parser("help")

        subparser = subparsers.add_parser("complete")
        subparser.add_argument("type", choices=["resources", "places", "matches", "match-names"])
        subparser.set_defaults(func=ClientSession.complete)

    subparser = subparsers.add_parser("monitor", help="monitor events from the coordinator")
    subparser.set_defaults(func=ClientSession.do_monitor)

    subparser = subparsers.add_parser("resources", aliases=("r",), help="list available resources")
    subparser.add_argument("-a", "--acquired", action="store_true")
    subparser.add_argument("-e", "--exporter")
    subparser.add_argument(
        "--sort-by-matched-place-change",
        action="store_true",
        help="sort by matched place's changed date (oldest first) and show place and date",
    )  # pylint: disable=line-too-long
    subparser.add_argument("match", nargs="?")
    subparser.set_defaults(func=ClientSession.print_resources)

    subparser = subparsers.add_parser("places", aliases=("p",), help="list available places")
    subparser.add_argument("-a", "--acquired", action="store_true")
    subparser.add_argument("-r", "--released", action="store_true")
    subparser.add_argument("--sort-last-changed", action="store_true", help="sort by last changed date (oldest first)")
    subparser.set_defaults(func=ClientSession.print_places, needs_resources=False)

    subparser = subparsers.add_parser("who", help="list acquired places by user")
    subparser.add_argument(
        "-e", "--show-exporters", action="store_true", help="show exporters currently used by each place"
    )
    subparser.set_defaults(func=ClientSession.print_who, needs_resources=False)

    subparser = subparsers.add_parser("show", help="show a place and related resources")
    subparser.set_defaults(func=ClientSession.print_place)

    subparser = subparsers.add_parser(
        "create",
        help="create a new place with the name specified via --place or the LG_PLACE environment variable",
    )
    subparser.set_defaults(func=ClientSession.create_place, needs_resources=False)

    subparser = subparsers.add_parser("delete", help="delete an existing place")
    subparser.set_defaults(func=ClientSession.del_place, needs_resources=False)

    subparser = subparsers.add_parser("add-alias", help="add an alias to a place")
    subparser.add_argument("alias")
    subparser.set_defaults(func=ClientSession.add_alias, needs_resources=False)

    subparser = subparsers.add_parser("del-alias", help="delete an alias from a place")
    subparser.add_argument("alias")
    subparser.set_defaults(func=ClientSession.del_alias, needs_resources=False)

    subparser = subparsers.add_parser("set-comment", help="update the place comment")
    subparser.add_argument("comment", nargs="+")
    subparser.set_defaults(func=ClientSession.set_comment, needs_resources=False)

    subparser = subparsers.add_parser("set-tags", help="update the place tags")
    subparser.add_argument("tags", metavar="KEY=VALUE", nargs="+", help="use an empty value for deletion")
    subparser.set_defaults(func=ClientSession.set_tags, needs_resources=False)

    subparser = subparsers.add_parser("add-match", help="add one (or multiple) match pattern(s) to a place")
    subparser.add_argument("patterns", metavar="PATTERN", nargs="+")
    subparser.set_defaults(func=ClientSession.add_match, needs_resources=False)

    subparser = subparsers.add_parser("del-match", help="delete one (or multiple) match pattern(s) from a place")
    subparser.add_argument("patterns", metavar="PATTERN", nargs="+")
    subparser.set_defaults(func=ClientSession.del_match, needs_resources=False)

    subparser = subparsers.add_parser("add-named-match", help="add one match pattern with a name to a place")
    subparser.add_argument("pattern", metavar="PATTERN")
    subparser.add_argument("name", metavar="NAME")
    subparser.set_defaults(func=ClientSession.add_named_match, needs_resources=False)

    subparser = subparsers.add_parser("acquire", aliases=("lock",), help="acquire a place")
    subparser.add_argument(
        "--allow-unmatched", action="store_true", help="allow missing resources for matches when locking the place"
    )
    subparser.set_defaults(func=ClientSession.acquire)

    subparser = subparsers.add_parser("release", aliases=("unlock",), help="release a place")
    subparser.add_argument(
        "-k", "--kick", action="store_true", help="release a place even if it is acquired by a different user"
    )
    subparser.set_defaults(func=ClientSession.release, needs_resources=False)

    subparser = subparsers.add_parser(
        "release-from",
        help="atomically release a place, but only if locked by a specific user",
        epilog="Note that this command returns success as long as the specified user no longer owns the place, "
        "meaning it may be acquired by another user or not at all.",
    )
    subparser.add_argument("acquired", metavar="HOST/USER", help="User and host to match against when releasing")
    subparser.set_defaults(func=ClientSession.release_from, needs_resources=False)

    subparser = subparsers.add_parser("share", aliases=("allow",), help="share a place with another user")
    subparser.add_argument("user", help="<host>/<username>")
    subparser.set_defaults(func=ClientSession.share, needs_resources=False)

    subparser = subparsers.add_parser("unshare", help="remove another user's access to a place")
    subparser.add_argument("user", help="<host>/<username>")
    subparser.set_defaults(func=ClientSession.unshare, needs_resources=False)

    subparser = subparsers.add_parser("env", help="generate a labgrid environment file for a place")
    subparser.set_defaults(func=ClientSession.print_env)

    subparser = subparsers.add_parser("power", aliases=("pw",), help="change (or get) a place's power status")
    subparser.add_argument("action", choices=["on", "off", "cycle", "get"])
    subparser.add_argument(
        "-t", "--delay", type=float, default=None, help="wait time in seconds between off and on during cycle"
    )
    subparser.add_argument("--name", "-n", help="optional resource name")
    subparser.set_defaults(func=ClientSession.power)

    subparser = subparsers.add_parser("io", help="change (or get) a digital IO status")
    subparser.add_argument("action", choices=["high", "low", "get"], help="action")
    subparser.add_argument("name", help="optional resource name", nargs="?")
    subparser.set_defaults(func=ClientSession.digital_io)

    subparser = subparsers.add_parser("console", aliases=("con",), help="connect to the console")
    subparser.add_argument(
        "-l", "--loop", action="store_true", help="keep trying to connect if the console is unavailable"
    )
    subparser.add_argument(
        "-o", "--listenonly", action="store_true", help="do not modify local terminal, do not send input from stdin"
    )
    subparser.add_argument("name", help="optional resource name", nargs="?")
    subparser.add_argument("--logfile", metavar="FILE", help="Log output to FILE", default=None)
    subparser.add_argument(
        "--keep-prompt",
        action=argparse.BooleanOptionalAction,
        default=os.environ.get("LG_CONSOLE_KEEP_PROMPT", "").strip().lower() in {"1", "true"},
        help="keep the Ctrl-T command prompt open after a command until q or Ctrl-C",
    )
    subparser.set_defaults(func=ClientSession.console)

    subparser = subparsers.add_parser("dfu", help="communicate with device in DFU mode")
    subparser.add_argument("action", choices=["download", "detach", "list"], help="action")
    subparser.add_argument("altsetting", help="altsetting name or number (download, detach only)", nargs="?")
    subparser.add_argument("filename", help="file to write into device (download only)", nargs="?")
    subparser.add_argument("--wait", type=float, default=10.0)
    subparser.add_argument("--name", "-n", help="optional resource name")
    subparser.set_defaults(func=ClientSession.dfu)

    subparser = subparsers.add_parser("fastboot", help="run fastboot")
    subparser.add_argument("fastboot_args", metavar="ARG", nargs=argparse.REMAINDER, help="fastboot arguments")
    subparser.add_argument("--wait", type=float, default=10.0)
    subparser.add_argument("--name", "-n", help="optional resource name")
    subparser.set_defaults(func=ClientSession.fastboot)

    subparser = subparsers.add_parser("flashscript", help="Run arbitrary script with arguments to flash device")
    subparser.add_argument("script", help="Flashing script")
    subparser.add_argument("script_args", metavar="ARG", nargs=argparse.REMAINDER, help="script arguments")
    subparser.add_argument("--name", "-n", help="optional resource name")
    subparser.set_defaults(func=ClientSession.flashscript)

    subparser = subparsers.add_parser("bootstrap", help="start a bootloader")
    subparser.add_argument("-w", "--wait", type=float, default=10.0)
    subparser.add_argument("filename", help="filename to boot on the target")
    subparser.add_argument("bootstrap_args", metavar="ARG", nargs=argparse.REMAINDER, help="extra bootstrap arguments")
    subparser.add_argument("--name", "-n", help="optional resource name")
    subparser.set_defaults(func=ClientSession.bootstrap)

    subparser = subparsers.add_parser("sd-mux", help="switch USB SD Muxer or get current mode")
    subparser.add_argument("action", choices=["dut", "host", "off", "client", "get"])
    subparser.add_argument("--name", "-n", help="optional resource name")
    subparser.set_defaults(func=ClientSession.sd_mux)

    subparser = subparsers.add_parser("usb-mux", help="switch USB Muxer")
    subparser.add_argument("links", choices=["off", "dut-device", "host-dut", "host-device", "host-dut+host-device"])
    subparser.add_argument("--name", "-n", help="optional resource name")
    subparser.set_defaults(func=ClientSession.usb_mux)

    subparser = subparsers.add_parser(
        "ssh",
        help="connect via ssh (with optional arguments)",
        epilog="Additional arguments are passed to the ssh subprocess.",
    )
    subparser.add_argument("--name", "-n", help="optional resource name")
    subparser.set_defaults(func=ClientSession.ssh)

    subparser = subparsers.add_parser("scp", help="transfer file via scp")
    subparser.add_argument("--name", "-n", help="optional resource name")
    subparser.add_argument("src", help="source path (use :dir/file for remote side)")
    subparser.add_argument("dst", help="destination path (use :dir/file for remote side)")
    subparser.set_defaults(func=ClientSession.scp)

    subparser = subparsers.add_parser(
        "rsync", help="transfer files via rsync", epilog="Additional arguments are passed to the rsync subprocess."
    )
    subparser.add_argument("--name", "-n", help="optional resource name")
    subparser.add_argument("src", help="source path (use :dir/file for remote side)")
    subparser.add_argument("dst", help="destination path (use :dir/file for remote side)")
    subparser.set_defaults(func=ClientSession.rsync)

    subparser = subparsers.add_parser("sshfs", help="mount via sshfs (blocking)")
    subparser.add_argument("--name", "-n", help="optional resource name")
    subparser.add_argument("path", help="remote path on the target")
    subparser.add_argument("mountpoint", help="local path")
    subparser.set_defaults(func=ClientSession.sshfs)

    subparser = subparsers.add_parser("forward", help="forward local port to remote target")
    subparser.add_argument("--name", "-n", help="optional resource name")
    subparser.add_argument(
        "--local",
        "-L",
        metavar="[LOCAL:]REMOTE",
        action=LocalPort,
        help="Forward local port LOCAL to remote port REMOTE. If LOCAL is unspecified, an arbitrary port will be chosen",
    )
    subparser.add_argument(
        "--remote",
        "-R",
        metavar="REMOTE:LOCAL",
        action=RemotePort,
        help="Forward remote port REMOTE to local port LOCAL",
    )
    subparser.set_defaults(func=ClientSession.forward)

    subparser = subparsers.add_parser("telnet", help="connect via telnet")
    subparser.set_defaults(func=ClientSession.telnet)

    subparser = subparsers.add_parser("video", help="start a video stream")
    subparser.add_argument("-q", "--quality", type=str, help="select a video quality (use 'list' to show options)")
    subparser.add_argument("-f", "--fps", action="store_true", help="Overlay FPS statistics")
    subparser.add_argument(
        "-c", "--controls", type=str, help="configure v4l controls (such as 'focus_auto=0,focus_absolute=40')"
    )
    subparser.add_argument("--name", "-n", help="optional resource name")
    subparser.set_defaults(func=ClientSession.video)

    subparser = subparsers.add_parser("audio", help="start a audio stream")
    subparser.add_argument("--name", "-n", help="optional resource name")
    subparser.set_defaults(func=ClientSession.audio)

    subparser = subparsers.add_parser("netns", help="start a network namespace with access to NetworkInterface")
    subparser.add_argument("--name", "-n", help="optional resource name")
    subparser.add_argument(
        "--address",
        "-a",
        type=ipaddress.ip_interface,
        action="append",
        default=[],
        help="assign address to interface (CIDR notation)",
    )
    subparser.add_argument("--mac-address", help="assign MAC address to interface")
    subparser.add_argument(
        "--nsenter",
        "-e",
        nargs="?",
        default=False,
        const="labgrid-nsenter",
        help="create nsenter wrapper script",
    )
    subparser.add_argument(
        "cmd", nargs=argparse.REMAINDER, help="command to execute in the namespace. If unspecified, $SHELL is invoked"
    )
    subparser.set_defaults(func=ClientSession.netns)

    tmc_parser = subparsers.add_parser("tmc", help="control a USB TMC device")
    tmc_parser.add_argument("--name", "-n", help="optional resource name")
    tmc_parser.set_defaults(func=lambda _: tmc_parser.print_help(file=sys.stderr))
    tmc_subparsers = tmc_parser.add_subparsers(
        dest="subcommand",
        title="available subcommands",
        metavar="SUBCOMMAND",
    )

    tmc_subparser = tmc_subparsers.add_parser("cmd", aliases=("c",), help="execute raw command")
    tmc_subparser.add_argument("command", nargs="+")
    tmc_subparser.set_defaults(func=ClientSession.tmc_command)

    tmc_subparser = tmc_subparsers.add_parser("query", aliases=("q",), help="execute raw query")
    tmc_subparser.add_argument("query", nargs="+")
    tmc_subparser.set_defaults(func=ClientSession.tmc_query)

    tmc_subparser = tmc_subparsers.add_parser("screen", help="show or save a screenshot")
    tmc_subparser.add_argument("action", choices=["show", "save"])
    tmc_subparser.set_defaults(func=ClientSession.tmc_screen)

    tmc_subparser = tmc_subparsers.add_parser("channel", help="use a channel")
    tmc_subparser.add_argument("channel", type=int)
    tmc_subparser.add_argument("action", choices=["info", "values"])
    tmc_subparser.set_defaults(func=ClientSession.tmc_channel)

    subparser = subparsers.add_parser(
        "write-files",
        help="copy files onto mass storage device",
        usage="%(prog)s [OPTION]... -T SOURCE DEST\n" + "       %(prog)s [OPTION]... [-t DIRECTORY] SOURCE...",
    )
    subparser.add_argument("-w", "--wait", type=float, default=10.0, help="storage poll timeout in seconds")
    subparser.add_argument(
        "-p",
        "--partition",
        type=int,
        choices=range(0, 256),
        metavar="0-255",
        default=1,
        help="partition number to mount or 0 to mount whole disk (default: %(default)s)",
    )
    group = subparser.add_mutually_exclusive_group()
    group.add_argument(
        "-t",
        "--target-directory",
        type=pathlib.PurePath,
        metavar="DIRECTORY",
        default=pathlib.PurePath("/"),
        help="copy all SOURCE files into DIRECTORY (default: partition root)",
    )
    group.add_argument("-T", action="store_true", dest="rename", help="copy SOURCE file and rename to DEST")
    subparser.add_argument("--name", "-n", help="optional resource name")
    subparser.add_argument("SOURCE", type=pathlib.PurePath, nargs="+", help="source file(s) to copy")
    subparser.add_argument("DEST", type=pathlib.PurePath, nargs="?", help="destination file name for SOURCE")
    subparser.set_defaults(func=ClientSession.write_files, parser=subparser)

    subparser = subparsers.add_parser("write-image", help="write an image onto mass storage")
    subparser.add_argument("-w", "--wait", type=float, default=10.0)
    subparser.add_argument("-p", "--partition", type=int, help="partition number to write to")
    subparser.add_argument("--skip", type=int, default=0, help="skip n 512-sized blocks at start of input")
    subparser.add_argument("--seek", type=int, default=0, help="skip n 512-sized blocks at start of output")
    subparser.add_argument(
        "--mode",
        dest="write_mode",
        type=Mode,
        choices=Mode,
        default=Mode.DD,
        help="Choose tool for writing images (default: %(default)s)",
    )
    subparser.add_argument("--name", "-n", help="optional resource name")
    subparser.add_argument("filename", help="filename to boot on the target")
    subparser.set_defaults(func=ClientSession.write_image)

    subparser = subparsers.add_parser("reserve", help="create a reservation")
    subparser.add_argument("--wait", action="store_true", help="wait until the reservation is allocated")
    subparser.add_argument("--shell", action="store_true", help="format output as shell variables")
    subparser.add_argument(
        "--prio", type=float, default=0.0, help="priority relative to other reservations (default 0)"
    )
    subparser.add_argument("filters", metavar="KEY=VALUE", nargs="+", help="required tags")
    subparser.set_defaults(func=ClientSession.create_reservation, needs_resources=False)

    subparser = subparsers.add_parser("cancel-reservation", help="cancel a reservation")
    subparser.add_argument(
        "reservation_id",
        type=str,
        nargs="?",
        help="the reservation id (previously called token)",
        metavar="reservation-id",
    )
    subparser.set_defaults(func=ClientSession.cancel_reservation, needs_resources=False)

    subparser = subparsers.add_parser("wait", help="wait for a reservation to be allocated")
    subparser.add_argument(
        "reservation_id",
        type=str,
        nargs="?",
        help="the reservation id (previously called token)",
        metavar="reservation-id",
    )
    subparser.set_defaults(func=ClientSession.wait_reservation, needs_resources=False)

    subparser = subparsers.add_parser("reservations", help="list current reservations")
    subparser.set_defaults(func=ClientSession.print_reservations, needs_resources=False)

    subparser = subparsers.add_parser(
        "export", help="export driver information to a file (needs environment with drivers)"
    )
    subparser.add_argument(
        "--format",
        dest="format",
        type=ExportFormat,
        choices=ExportFormat,
        default=ExportFormat.SHELL_EXPORT,
        help="output format (default: %(default)s)",
    )
    subparser.add_argument("filename", help="output filename")
    subparser.set_defaults(func=ClientSession.export)

    subparser = subparsers.add_parser("version", help="show version")
    subparser.set_defaults(func=ClientSession.print_version, needs_resources=False)

    adb_subparser = subparsers.add_parser("adb", help="Run Android Debug Bridge")
    adb_subparser.add_argument("--name", "-n", help="optional resource name")
    adb_subparser.add_argument(
        "adb_args", nargs=argparse.REMAINDER, help="adb command to execute (e.g. 'shell', 'devices', etc.)"
    )
    adb_subparser.set_defaults(func=ClientSession.adb)

    adb_subparsers = adb_subparser.add_subparsers(dest="adb_command")
    scrcpy_subparser = adb_subparsers.add_parser("scrcpy", help="Run scrcpy to remote control an android device")
    scrcpy_subparser.add_argument("--name", "-n", help="optional resource name")
    scrcpy_subparser.set_defaults(func=ClientSession.scrcpy)

    subparser = subparsers.add_parser("edit", help="edit remote place config")
    subparser.set_defaults(func=ClientSession.edit_remote_place_config, needs_resources=False)

    return parser


def main():
    import inspect

    basicConfig(
        level=logging.WARNING,
        stream=sys.stderr,
    )

    StepLogger.start()
    processwrapper.enable_logging()

    place = os.environ.get("LG_PLACE", None)
    state = os.environ.get("LG_STATE", None)
    initial_state = os.environ.get("LG_INITIAL_STATE", None)

    parser = get_parser()

    # make any leftover arguments available for some commands
    args, leftover = parser.parse_known_args()
    if args.command not in ["ssh", "rsync", "forward", "adb", "scrcpy"]:
        args = parser.parse_args()
    else:
        args.leftover = leftover

    # handle dynamic defaults
    if args.config is None:
        args.config = os.environ.get("LG_ENV")

    if args.place is None:
        args.place = place

    if args.state is None:
        args.state = state

    if args.initial_state is None:
        args.initial_state = initial_state

    if args.command == "complete":
        args.needs_resources = args.type == "resources"

    if args.command in ["cancel-reservation", "wait"] and args.reservation_id is None:
        reservation_id = _get_reservation_id_from_env()
        if reservation_id:
            args.reservation_id = reservation_id
        else:
            print("Please provide a reservation id (previously called token)", file=sys.stderr)
            exit(1)

    if args.verbose:
        logging.getLogger().setLevel(logging.INFO)
    if args.verbose > 1:
        logging.getLogger().setLevel(logging.CONSOLE)
    if args.debug or args.verbose > 2:
        logging.getLogger().setLevel(logging.DEBUG)

    if not args.config and (args.state or args.initial_state):
        print("Setting the state requires a configuration file", file=sys.stderr)
        exit(1)
    if args.initial_state and not args.state:
        print("Setting the initial state requires a desired state", file=sys.stderr)
        exit(1)

    if args.proxy:
        proxymanager.force_proxy(args.proxy)

    env = None
    if args.config:
        env = Environment(config_file=args.config)

    role = None
    if args.command != "reserve" and env and env.config.get_targets():
        if args.place:
            if not args.place.startswith("+"):
                role = find_role_by_place(env.config.get_targets(), args.place)
                if not role:
                    print(f"RemotePlace {args.place} not found in configuration file", file=sys.stderr)
                    exit(1)
                print(f"Selected role {role} from configuration file")
        else:
            role, args.place = find_any_role_with_place(env.config.get_targets())
            if not role:
                print("No RemotePlace found in configuration file", file=sys.stderr)
                exit(1)
            print(f"Selected role {role} and place {args.place} from configuration file")

    extra = {
        "args": args,
        "env": env,
        "role": role,
        "prog": parser.prog,
        "_subscribe_resources": args.needs_resources,
    }

    if args.command and args.command != "help":
        exitcode = 0
        try:
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

            try:
                coordinator_address = args.coordinator or env.config.get_option("coordinator_address")
            except (AttributeError, KeyError):
                # in case of no env or not set, use LG_COORDINATOR env variable or default
                coordinator_address = os.environ.get("LG_COORDINATOR", "127.0.0.1:20408")

            tls = args.tls
            cacert = args.cacert
            if env:
                tls = env.config.get_option("coordinator_tls", tls)
                if isinstance(tls, str):
                    tls = tls.strip().lower() == "true"
                else:
                    tls = tls is True

                if not cacert:
                    cacert = env.config.get_option("coordinator_cacert", "")
                    if cacert:
                        cacert = env.config.resolve_path(str(cacert))

            logging.debug('Starting session with "%s"', coordinator_address)
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            session = start_session(
                coordinator_address,
                extra=extra,
                credentials=get_client_credentials(tls, cacert),
                debug=args.debug,
                loop=loop,
            )
            logging.debug("Started session")

            try:
                if inspect.iscoroutinefunction(args.func):
                    if getattr(args.func, "needs_target", False):
                        place = session.get_acquired_place()
                        target = session._get_target(place)
                        coro = args.func(session, place, target)
                    else:
                        coro = args.func(session)
                    session.loop.run_until_complete(coro)
                else:
                    args.func(session)
            finally:
                logging.debug("Stopping session")
                session.loop.run_until_complete(session.stop())
                session.loop.run_until_complete(session.close())
                logging.debug("Stopping loop")
                session.loop.close()
        except (NoResourceFoundError, NoDriverFoundError, InvalidConfigError) as e:
            if args.debug:
                traceback.print_exc(file=sys.stderr)
            else:
                print(f"{parser.prog}: error: {e}", file=sys.stderr)

            if isinstance(e, NoResourceFoundError):
                if e.found:
                    print("Found multiple resources but no name was given, available names:", file=sys.stderr)
                    for res in e.found:
                        print(f"{res.name}", file=sys.stderr)
                else:
                    print(
                        "This may be caused by disconnected exporter or wrong match entries.\nYou can use the 'show' command to review all matching resources.",
                        file=sys.stderr,
                    )  # pylint: disable=line-too-long
            elif isinstance(e, NoDriverFoundError):
                print(
                    "This is likely caused by an error or missing driver in the environment configuration.",
                    file=sys.stderr,
                )  # pylint: disable=line-too-long
            elif isinstance(e, InvalidConfigError):
                print(
                    "This is likely caused by an error in the environment configuration or invalid\nresource information provided by the coordinator.",
                    file=sys.stderr,
                )  # pylint: disable=line-too-long

            exitcode = 1
        except ServerError as e:
            print(f"Server error: {e}", file=sys.stderr)
            exitcode = 1
        except InteractiveCommandError as e:
            if args.debug:
                traceback.print_exc(file=sys.stderr)
            exitcode = e.exitcode
        except (Error, ErrorGroup) as e:
            if args.debug:
                traceback.print_exc(file=sys.stderr)
            else:
                print(f"{parser.prog}: {e}", file=sys.stderr)
            exitcode = 1
        except KeyboardInterrupt:
            exitcode = 1
        except Exception:  # pylint: disable=broad-except
            traceback.print_exc(file=sys.stderr)
            exitcode = 2
        exit(exitcode)
    else:
        parser.print_help(file=sys.stderr)


if __name__ == "__main__":
    main()
