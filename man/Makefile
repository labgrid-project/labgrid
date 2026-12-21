PAGES := labgrid-client.1 labgrid-coordinator.1 labgrid-exporter.1 labgrid-device-config.5 labgrid-pytest.7 labgrid-suggest.1
COMPRESSED := labgrid-client.1.gz labgrid-coordinator.1.gz labgrid-exporter.1.gz labgrid-device-config.5.gz labgrid-pytest.7.gz labgrid-suggest.1.gz

all: $(PAGES)

compressed: $(COMPRESSED)

# Keep the tracked man pages independent of the Docutils version.
$(PAGES): %: ../doc/.build/man/%
	sed '2s/Docutils [^ ]* manpage writer/Docutils manpage writer/' $< > $@

../doc/.build/man/%:
	$(MAKE) -C ../doc man

%.gz : %
	gzip $<


.PHONY: clean
clean:
	rm -f $(COMPRESSED) $(PAGES)
