NXP Robotics MCU examples
=========================

Example labgrid configuration for the NXP Mobile Robotics platforms.

Unlike the i.MX MPU boards, these targets are not bootstrapped with ``uuu``/SDP.
Firmware is written to absolute flash addresses through a debug probe, so a
bootloader plus application layout needs one load per image.

Platforms and tools
-------------------

===================================== ============================= ==========================================
Platform                              Tool                          Notes
===================================== ============================= ==========================================
MR-MCXN-T1 (OFLO / GNSS / IO shields) LinkServer over MCU-Link      MCXN947, Zephyr with MCUboot, two images
MR-VMU-Tropic                         LinkServer over MCU-Link      i.MX RT1064, PX4/NuttX, bootloader plus app
MR-ESC-AM32-MCXA133                   SWD probe                     MCX A running AM32, still to be confirmed
MR-NavQ95 (Cortex-M)                  pyocd                         M7 RTOS firmware in NOR flash
MR-NavQ95 (Cortex-A)                  uuu                           Linux image, use the existing UUUDriver
===================================== ============================= ==========================================

Files
-----

``exporter.yaml``
  Exporter groups for all of the places. The pure MCU boards only have two
  cables, so each group holds just a console and a probe. There is deliberately
  no ``NetworkPowerPort`` on those, because the boards have no switchable
  outlet.

``mr-mcxn-t1-oflo.yaml``
  Local environment for the Optical Flow shield. The GNSS and IO shields use the
  same layout, only the images differ.

``vmu-tropic-remote.yaml``
  Remote (``RemotePlace``) environment for MR-VMU-Tropic.

``mr-navq95-cortex-m.yaml``
  Remote environment for the NavQ95 Cortex-M, flashed with pyocd.

Usage
-----

Get the images first, with the NXP Robotics SDK::

   west sdk download --platform mr-mcxn-t1     # or: tropic, ...

Then flash from the command line, passing the images as ``ADDR FILE`` pairs::

   labgrid-client -p mr-mcxn-t1-oflo-bu01 acquire
   labgrid-client -p mr-mcxn-t1-oflo-bu01 mcu-flash flash \
       0x10000000 mcuboot.bin \
       0x10014000 zephyr.signed.bin
   labgrid-client -p mr-mcxn-t1-oflo-bu01 console

The same works through fc-client, which passes everything through::

   fc-client -r mr-mcxn-t1-oflo-bu01 mcu-flash flash \
       0x10000000 /tftpboot/mr-mcxn-t1-oflo-bu01_mcuboot.bin \
       0x10014000 /tftpboot/mr-mcxn-t1-oflo-bu01_zephyr.signed.bin

During development only the application usually changes, so write just that
one::

   fc-client -r mr-mcxn-t1-oflo-bu01 mcu-flash load \
       0x10014000 /tftpboot/mr-mcxn-t1-oflo-bu01_zephyr.signed.bin

The image paths are resolved on the client first; if the file is not there, the
same path is looked for on the exporter and used as-is. That means a client on a
different host can flash images that already live on the exporter, without
copying them over first.

Alternatively, keep the images in the board config and let the driver find them.
Then nothing has to be given on the command line at all::

   fc-client -r mr-mcxn-t1-oflo-bu01 mcu-flash flash

This works because the driver itself looks up
``labgrid-config/boards/<place>_remote.yaml`` when it is created without an
environment, following the same convention as ``boot_sw`` and ``cleanup``, and
takes ``device``, ``images`` and ``tools`` from there. Since the lookup lives in
the driver rather than in the client, it also applies when the driver is used
directly from Python. The search covers the current directory,
``~/labgrid-config`` and ``~/.fc_env/labgrid-tests/labgrid-config``; set
``LG_CONFIG_DIR`` to point at a checkout elsewhere, or pass ``-c``/``LG_ENV``
for a specific file. Arguments passed explicitly always win over the config.

or from Python, which also reaches the console in one step::

   from labgrid import Environment

   t = Environment("mr-mcxn-t1-oflo.yaml").get_target("main")
   t.get_driver("MCUStrategy").transition("shell")

Several probes on one host
--------------------------

A bench normally has more than one probe plugged into the same exporter, for
instance one MCU-Link per MR-MCXN-T1 shield plus a J-Link for something else.
The drivers therefore always tell the tool which probe to use, passing the
probe's USB serial number as ``--probe`` (LinkServer) or ``-u`` (pyocd). For
LinkServer the option precedes the device name, as in
``LinkServer flash --probe JXBUBRGU MCXN947 load --addr ... <file>``, since its
usage is ``flash [OPTIONS] DEVICE COMMAND``.

That serial is taken from the bound ``USBDebugger`` resource, so matching each
probe on its own ``ID_SERIAL_SHORT`` in ``exporter.yaml`` is all that is needed::

   mr-mcxn-t1-oflo-bu01:
     USBDebugger:
       match:
         ID_SERIAL_SHORT: 'OFLO01-PROBE'

   mr-mcxn-t1-gnss-bu01:
     USBDebugger:
       match:
         ID_SERIAL_SHORT: 'GNSS01-PROBE'

Use ``labgrid-suggest`` to read the serials off the bench. To override the
detected value, set ``probe_serial`` on the driver (or ``probe_uid`` for pyocd).
``LinkServerDriver`` also accepts ``probe_index``, but indices shift when probes
are re-plugged or the host reboots, so prefer the serial.

Troubleshooting
---------------

``the USBDebugger resource is not available on the exporter``
  The exporter's udev match does not match any connected probe. Check
  ``labgrid-client -p <place> show``: if the ``NetworkUSBDebugger`` shows
  ``'avail': False`` with ``usb_serial: None`` and all other fields ``None``,
  nothing matched.

  The usual cause is putting a device path in ``ID_SERIAL_SHORT``, which expects
  a **serial number**. Find the real value with::

     pyocd list                  # the 'Unique ID' column
     labgrid-suggest             # prints a ready-made match block

  Then fix the exporter config and restart the exporter::

     USBDebugger:
       match:
         ID_SERIAL_SHORT: '600111935'

  A path such as ``usb-0000:00:14.0-6.3.4.4/input0`` belongs to ``ID_PATH``, and
  the ``/input0`` suffix refers to an input device rather than the probe.

``place has no USBDebugger resource``
  The place has no probe at all. Add a ``USBDebugger`` to the exporter group and
  make sure the place's match covers it.

``no device configured for LinkServerDriver``
  The board config was not found, so the driver was created without its
  ``device``. Run with ``-v`` to see which paths were tried; the config must be
  at ``labgrid-config/boards/<place>_remote.yaml`` under one of the searched
  roots. Point at it with::

     export LG_CONFIG_DIR=~/.fc_env/labgrid-tests/labgrid-config

  If the config genuinely does not define a device, add one: ``MCXN947`` for
  MR-MCXN-T1, ``MIMXRT1064xxxxA:EVK-MIMXRT1064`` for MR-VMU-Tropic, or
  ``mimx95_cm7_mx25um`` for the MR-NavQ95 Cortex-M. As a one-off, ``--device``
  overrides it.

``bash: LinkServer: command not found``
  The command runs over SSH on the exporter, and that non-interactive shell has
  a minimal ``PATH`` which usually excludes ``/usr/local/LinkServer_*``. Give the
  absolute path in the ``tools`` section of the board config, so every user gets
  it::

     tools:
       linkserver: '/usr/local/LinkServer_24.9.75/LinkServer'

  Find it on the exporter with ``ls -d /usr/local/LinkServer_*`` or
  ``command -v LinkServer``. Verify the non-interactive lookup with::

     ssh <exporter> -- /usr/local/LinkServer_24.9.75/LinkServer --version

  ``--tool`` overrides it for a single run. The same applies to ``pyocd``,
  especially when it lives in a virtualenv.

Caveats
-------

* ``LinkServer flash`` has no remote mode, so it must run on the host physically
  wired to the board. With labgrid that is the exporter, and the driver runs the
  command there using the resource's command prefix. The exporter therefore
  needs LinkServer installed.
* The MCXN-T1 signed application must go to the slot0 address ``0x10014000``
  (flash base plus slot0 offset ``0x14000``). MCUboot lives at the flash base and
  chainloads the signed image; writing an unsigned image at ``0x10000000`` will
  not boot.
* The i.MX95 pyocd targets need the NXP-Robotics pyOCD fork, branch
  ``pr-imx95``. NOR writes are not fully stable, so the driver's ``retries``
  option repeats the command as the SDK documentation recommends.
* These boards mostly have no controllable power supply, so ``MCUStrategy``
  performs a probe reset instead of a power cycle.
