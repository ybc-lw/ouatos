.PHONY: all build clean test

all: build

build:
	@set -e; if [ "$$(id -u)" -ne 0 ]; then \
		sudo python3 simvllm/build_wheel.py; \
		sudo python3 -B bootstrap/build.py; \
		if command -v time >/dev/null 2>&1; then \
			time sudo tar -I 'zstd -19 -T0' --numeric-owner --xattrs --xattrs-include='*' -cf build/rootfs.tar.zst -C build/rootfs .; \
		else \
			sudo tar -I 'zstd -19 -T0' --numeric-owner --xattrs --xattrs-include='*' -cf build/rootfs.tar.zst -C build/rootfs .; \
		fi; \
		(cd build && sudo python3 -B ../installer/build_iso.py rootfs.tar.zst --work iso-work); \
	else \
		python3 simvllm/build_wheel.py; \
		python3 -B bootstrap/build.py; \
		if command -v time >/dev/null 2>&1; then \
			time tar -I 'zstd -19 -T0' --numeric-owner --xattrs --xattrs-include='*' -cf build/rootfs.tar.zst -C build/rootfs .; \
		else \
			tar -I 'zstd -19 -T0' --numeric-owner --xattrs --xattrs-include='*' -cf build/rootfs.tar.zst -C build/rootfs .; \
		fi; \
		(cd build && python3 -B ../installer/build_iso.py rootfs.tar.zst --work iso-work); \
	fi

clean:
	@if [ "$$(id -u)" -ne 0 ]; then \
		sudo rm -rf build assets/resources/simvllm-*.whl; \
		sudo find . -type d -name '__pycache__' -exec rm -rf {} +; \
		sudo find . -type f \( -name '.DS_Store' -o -name '._*' -o -name '*Zone.Identifier' \) -delete; \
	else \
		rm -rf build assets/resources/simvllm-*.whl; \
		find . -type d -name '__pycache__' -exec rm -rf {} +; \
		find . -type f \( -name '.DS_Store' -o -name '._*' -o -name '*Zone.Identifier' \) -delete; \
	fi

test:
	@if [ "$$(id -u)" -ne 0 ]; then \
		sudo python3 tests/run.py rootfs; \
	else \
		python3 tests/run.py rootfs; \
	fi
