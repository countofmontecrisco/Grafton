PREFIX ?= $(HOME)/.local
JSON_C ?= /opt/homebrew/opt/json-c
ALPINE ?= alpine:latest
WARN = -Wall -Wextra -Werror -Wformat=2
CFLAGS ?= -O3 -flto -mcpu=apple-m1 -fstack-protector-strong
SRC = src/terminal.c src/peer.c src/control.c src/main.c src/runtime.c src/bridge.c
.PHONY: image all install test bench bench-session bench-agent sanitize setup
all: grafton native

setup:
	@JSON_C="$(JSON_C)" PREFIX="$(PREFIX)" script/setup.sh

.build/grafton-vz: native/host.m native/channel.h native/storage.h native/virtualization.plist
	@mkdir -p .build
	$(CC) $(WARN) $(CFLAGS) -fobjc-arc -framework Virtualization -framework AppKit native/host.m -o $@
	codesign --force -s - --entitlements native/virtualization.plist $@

.build/job.h: native/job.sh
	@mkdir -p .build
	@{ cat $<; printf '\000'; } | xxd -i -n job > $@

.build/grafton-worker: native/worker.c native/channel.h .build/job.h
	$(CC) $(WARN) $(CFLAGS) -I.build native/worker.c -o $@

.PHONY: native
.build/grafton-peer.dylib: src/peer.c
	@mkdir -p .build
	$(CC) $(WARN) $(CFLAGS) -dynamiclib $< -o $@

native: .build/grafton-peer.dylib .build/grafton-vz .build/grafton-worker
	@cp native/install-worker.sh .build/install-worker.sh

.build/relay: guest/main.c src/wire.h
	@mkdir -p .build
	@echo "Compiling static arm64 relay in a disposable Apple Container..."
	@cat src/wire.h guest/main.c | sed -e '/^#pragma once/d' -e '/^#include "wire.h"/d' | \
	container run --progress none --rm -i $(ALPINE) sh -ec \
	'apk add -q --no-cache gcc musl-dev binutils >&2; gcc $(WARN) -O3 -static -s -fstack-protector-strong -x c -o /tmp/relay -; cat /tmp/relay' > $@.tmp
	@file $@.tmp | grep -q 'ELF.*ARM aarch64' && mv $@.tmp $@

.build/relay.h: .build/relay
	xxd -i -n relay $< | sed 's/^unsigned/static const unsigned/' > $@

.build/put.h: guest/put.sh
	@mkdir -p .build
	@{ cat $<; printf '\000'; } | xxd -i -n put_script > $@

.build/controller.h: control/embed.py control/manager.py control/scoped_mlx.py control/t3_node.py guest/t3-node.sh guest/browse.js guest/mac.c image/coder.c
	@mkdir -p .build
	@python3 control/embed.py > .build/controller.bin
	@xxd -i -n controller .build/controller.bin > $@

.PHONY: test-codex
test-codex: grafton
	python3 tests/cloud.py

image:
	container build -t grafton-dev:0.3 -f image/Containerfile image

grafton: .build/controller.h $(SRC) src/app.h src/session.h src/requests.h src/wire.h .build/relay.h .build/put.h
	$(CC) $(WARN) $(CFLAGS) -I.build -I$(JSON_C)/include $(SRC) $(JSON_C)/lib/libjson-c.a -lcurl -o $@

install: grafton native
	install -d "$(PREFIX)/bin"
	install -m 755 grafton "$(PREFIX)/bin/grafton"
	install -d "$(PREFIX)/libexec/grafton"
	install -m 755 .build/grafton-peer.dylib .build/grafton-vz .build/grafton-worker native/install-worker.sh "$(PREFIX)/libexec/grafton/"
test: grafton native
	$(CC) $(WARN) -Isrc tests/protocol.c -o .build/protocol-test
	.build/protocol-test
	$(CC) $(WARN) -Inative tests/channel.c -o .build/channel-test
	.build/channel-test
	python3 tests/adapters.py
	python3 tests/integration.py
bench: grafton
	python3 tests/bench.py
bench-session: grafton native
	python3 tests/bench_session.py
bench-agent: grafton native
	python3 tests/bench_agent.py
sanitize: .build/relay.h .build/controller.h .build/put.h
	$(CC) $(WARN) -g -O1 -fsanitize=address,undefined -Isrc tests/protocol.c -o .build/protocol-test
	.build/protocol-test
	$(CC) $(WARN) -g -O1 -fsanitize=address,undefined -Inative tests/channel.c -o .build/channel-test
	.build/channel-test
	$(CC) $(WARN) -g -O1 -fsanitize=address,undefined -I.build -I$(JSON_C)/include $(SRC) $(JSON_C)/lib/libjson-c.a -lcurl -o .build/checked
	GRAFTON_BIN="$(CURDIR)/.build/checked" python3 tests/integration.py

.PHONY: test-workspaces
test-workspaces: grafton
	python3 tests/workspaces.py

.PHONY: test-recovery
test-recovery: grafton
	python3 tests/recovery.py

.PHONY: test-mac
test-mac: grafton
	python3 tests/mac_gateway.py

.PHONY: test-mlx
test-mlx: grafton native
	python3 tests/mlx_gateway.py

.PHONY: test-isolation
test-isolation: grafton native
	python3 tests/isolation.py

.PHONY: test-apfs
test-apfs: grafton native
	python3 tests/apfs.py

.PHONY: test-forks
test-forks: grafton native
	python3 tests/forks.py

.PHONY: test-projects
test-projects: grafton native
	python3 tests/projects.py

.PHONY: test-t3
test-t3: grafton native
	python3 tests/t3_nodes.py
