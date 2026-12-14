=====================
 labgrid-coordinator
=====================

labgrid-coordinator managing labgrid resources and places
=========================================================

SYNOPSIS
--------

``labgrid-coordinator`` ``--help``

DESCRIPTION
-----------
Labgrid is a scalable infrastructure and test architecture for embedded (linux)
systems.

This is the man page for the coordinator. Clients and exporters connect to the
coordinator to publish resources, manage place configuration and handle mutual
exclusion.

OPTIONS
-------
-h, --help
    display command line help
-l ADDRESS, --listen ADDRESS
    make coordinator listen on host and port (``HOST:PORT``), defaults to
    ``[::]:20408``
--tls
    enable TLS gRPC channel
--cert
    path to server TLS certificate (in PEM format)
--key
    path to TLS key (in PEM format)
-d, --debug
    enable debug mode (deployments with a large number of exported resources
    will suffer from performance overhead)
--restore-acquired
    keep places acquired across a restart of the coordinator, see
    `ACQUIRED PLACES ACROSS RESTARTS`_
--hold-grace SECONDS
    how long a place acquired with ``labgrid-client acquire --hold`` stays
    acquired after its client disconnected, defaults to 60 seconds
--pystuck
    enable `pystuck <https://github.com/alonho/pystuck>`_ for debugging
--pystuck-port PORT
    use a different pystuck port than 6666

ACQUIRED PLACES ACROSS RESTARTS
-------------------------------

The coordinator stores the places in ``places.yaml`` in its working directory,
including which user has acquired them.
By default, it does not restore the acquisitions on startup, so a restart
releases all places.

With ``--restore-acquired``, the coordinator restores the acquired places, the
users they are shared with and their resources.
The exporters reconnect after the restart and the coordinator acquires the
resources for their places again, as it does when an exporter restarts.
Until then, ``labgrid-client show`` lists them as orphaned resources.
Reservations are not stored, so a place acquired through a reservation stays
acquired, but without its reservation.

Places acquired with ``labgrid-client acquire --hold`` are restored as well.
Their tokens are stored in ``holds.yaml``.
The coordinator releases such a place if its client does not resume the hold
within the grace period (``--hold-grace``) after the start.

The coordinator saves its state at most 15 seconds after a change and when it
is stopped with SIGINT or SIGTERM.
Changes during the last seconds before a crash may be lost.

TLS WITH A REVERSE PROXY
------------------------

Instead of enabling TLS in ``labgrid-coordinator`` directly, a reverse proxy can
terminate TLS and forward cleartext gRPC to the coordinator. For example, with
``nginx``:

.. code-block:: nginx

   server {
       listen 20407 ssl http2;
       server_name labgrid.example.com;

       ssl_certificate     /etc/ssl/labgrid-coordinator.crt;
       ssl_certificate_key /etc/ssl/labgrid-coordinator.key;

       location / {
           grpc_pass grpc://127.0.0.1:20408;
       }
   }

In this setup, start ``labgrid-coordinator`` without ``--tls`` and point
``labgrid-client`` and ``labgrid-exporter`` at the reverse proxy using
``--tls``.


SEE ALSO
--------

``labgrid-client``\(1), ``labgrid-exporter``\(1)
