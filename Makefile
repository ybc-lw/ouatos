
.PHONY: all build clean test

all: build

build:
	@if [ "$$(id -u)" -eq 0 ]; then \
		sudo python3 bootstrap/build.py; \
		if command -v time >/dev/null 2>&1; then \
			time sudo tar -I 'zstd -19 -T0' --numeric-owner --xattrs --xattrs-include='*' -cf rootfs.tar.zst -C rootfs .; \
		else \
			sudo tar -I 'zstd -19 -T0' --numeric-owner --xattrs --xattrs-include='*' -cf rootfs.tar.zst -C rootfs .; \
		fi; \
		sudo python3 installer/build_iso.py rootfs.tar.zst; \
	else \
		python3 bootstrap/build.py; \
		if command -v time >/dev/null 2>&1; then \
			time tar -I 'zstd -19 -T0' --numeric-owner --xattrs --xattrs-include='*' -cf rootfs.tar.zst -C rootfs .; \
		else \
			tar -I 'zstd -19 -T0' --numeric-owner --xattrs --xattrs-include='*' -cf rootfs.tar.zst -C rootfs .; \
		fi; \
		python3 installer/build_iso.py rootfs.tar.zst; \
	fi

clean:
	@if [ "$$(id -u)" -eq 0 ]; then \
		sudo rm -rf rootfs rootfs.tar.zst *.iso; \
		sudo find . -type d -name '__pycache__' -exec rm -rf {} +; \
		sudo find . -type f \( -name '.DS_Store' -o -name '._*' -o -name '*Zone.Identifier' \) -delete; \
	else \
		rm -rf rootfs rootfs.tar.zst *.iso; \
		find . -type d -name '__pycache__' -exec rm -rf {} +; \
		find . -type f \( -name '.DS_Store' -o -name '._*' -o -name '*Zone.Identifier' \) -delete; \
	fi

test:
	@if [ "$$(id -u)" -eq 0 ]; then \
		sudo python3 tests/run.py rootfs; \
	else \
		python3 tests/run.py rootfs; \
	fi
