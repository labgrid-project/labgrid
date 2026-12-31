PAGES := labgrid-client.1 labgrid-coordinator.1 labgrid-exporter.1 labgrid-device-config.5 labgrid-pytest.7 labgrid-suggest.1
COMPRESSED := labgrid-client.1.gz labgrid-coordinator.1.gz labgrid-exporter.1.gz labgrid-device-config.5.gz labgrid-pytest.7.gz labgrid-suggest.1.gz

# separate build directory (relative to doc/), so the man pages are always
# generated from scratch without touching the cache of other doc builds
BUILDDIR := .build/manpages

all: $(PAGES)

compressed: $(COMPRESSED)

# Sphinx cannot track changes to content generated from autoprogram, so always
# rebuild everything in a fresh build directory
.PHONY: sphinx-man
sphinx-man:
	rm -rf ../doc/$(BUILDDIR)
	$(MAKE) -C ../doc man BUILDDIR=$(BUILDDIR)

$(PAGES): sphinx-man
	cp ../doc/$(BUILDDIR)/man/$@ $@

%.gz : %
	gzip $<


.PHONY: clean
clean:
	rm -f $(COMPRESSED) $(PAGES)
	rm -rf ../doc/$(BUILDDIR)
