.PHONY: test check
test:
	python3 -m unittest discover -s tests -v
check:
	bin/platform-site check inventory/booy-prod
