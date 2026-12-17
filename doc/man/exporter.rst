.. _labgrid-exporter:

==================
 labgrid-exporter
==================

labgrid-exporter interface to control boards
============================================

SYNOPSIS
--------

``labgrid-exporter`` ``--help``

``labgrid-exporter`` ``*.yaml``

DESCRIPTION
-----------
Labgrid is a scalable infrastructure and test architecture for embedded (linux) systems.

This is the man page for the exporter, supporting the export of serial ports,
USB devices and various other controllers.

OPTIONS
-------
-h, --help
    display command line help
-c, --coordinator
    coordinator ``HOST[:PORT]`` to connect to, defaults to ``127.0.0.1:20408``
--tls
    enable TLS gRPC channel
--cacert
    path to CA certificate or CA bundle for verifying the coordinator (in PEM format)
-i, --isolated
    enable isolated mode (always request SSH forwards, implies --fqdn)
-n, --name
    the public name of the exporter
--hostname
    hostname (or IP) published for accessing resources (defaults to the system hostname, or FQDN if --fqdn or --isolated is given)
--fqdn
    use fully qualified domain name as default for hostname
-d, --debug
    enable debug mode
--pystuck
    enable `pystuck <https://github.com/alonho/pystuck>`_ for debugging
--pystuck-port PORT
    use a different pystuck port than 6667

-i / --isolated
~~~~~~~~~~~~~~~
This option enables isolated mode, which causes all exported resources being
marked as requiring SSH connection forwarding.
Isolated mode is useful when resources (such as NetworkSerialPorts) are not
directly accessible from the clients.
The client will then use SSH to create a port forward to the resource when
needed.
The published hostname, given with --hostname or otherwise the fully qualified
domain name, is used as the SSH host for the port forwards as well as for file
transfers and remote agents, so clients only need to reach this one name.

-n / --name
~~~~~~~~~~~
This option is used to configure the exporter name under which resources are
registered with the coordinator, which is useful when running multiple
exporters on the same host.
It defaults to the system hostname.

--hostname
~~~~~~~~~~
For resources like USBSerialPort, USBGenericExport or USBSigrokExport, the
exporter needs to provide a host name to set the exported value of the "host"
key.
It defaults to the system hostname, or to the fully qualified domain name if
--fqdn or --isolated is given.
If this name is not resolvable via DNS, this option can be used to override
this default with another name (or an IP address).

--fqdn
~~~~~~
In some networks the fully qualified domain name may be needed to reach resources
on an exporter. This option changes the default to fqdn when no --hostname is
explicitly set. It is implied by --isolated.

CONFIGURATION
-------------
The exporter uses a YAML configuration file which defines groups of related
resources.
See <https://labgrid.readthedocs.io/en/latest/configuration.html#exporter-configuration>
for more information.

ENVIRONMENT VARIABLES
---------------------
The following environment variables can be used to configure labgrid-exporter.

LG_COORDINATOR
~~~~~~~~~~~~~~
This variable can be used to set the default coordinator in the format
``HOST[:PORT]`` (instead of using the ``-c`` option).

LG_GRPC_KEEPALIVE_TIME_MS
~~~~~~~~~~~~~~~~~~~~~~~~~
Set the interval in milliseconds after which a gRPC keepalive ping is sent to
the coordinator. This must not be less than the coordinator's
``LG_GRPC_MIN_PING_INTERVAL_MS`` (default 5000 ms), otherwise the coordinator
disconnects the exporter. If unspecified, defaults to 7500 ms.

LG_GRPC_KEEPALIVE_TIMEOUT_MS
~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Set the time in milliseconds to wait for evidence that the connection is still alive
before the connection to the coordinator is considered broken. If unspecified,
defaults to 10000 ms.

LG_GRPC_PING_TIMEOUT_MS
~~~~~~~~~~~~~~~~~~~~~~~
Set the time in milliseconds to wait for the acknowledgement of any HTTP/2 ping
(including keepalive pings) before the connection is considered broken. If
unspecified, defaults to 10000 ms.

EXAMPLES
--------

Start the exporter with the configuration file ``my-config.yaml``:

.. code-block:: bash

   $ labgrid-exporter my-config.yaml

Same as above, but with name ``myname``:

.. code-block:: bash

   $ labgrid-exporter -n myname my-config.yaml

Same as above, but connecting to a ``labgrid-coordinator`` that uses TLS gRPC channels:

.. code-block:: bash

    $ labgrid-exporter --tls [--cacert PATH] -n myname my-config.yaml

SEE ALSO
--------

``labgrid-client``\(1), ``labgrid-device-config``\(5)
