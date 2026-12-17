.PHONY: up status stop check rebuild
up status stop rebuild:
	./scripts/demo.sh $@
check:
	./scripts/verify.sh
