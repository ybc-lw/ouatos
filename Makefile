
.PHONY: all build clean

all: build

build:
	sudo python3 bootstrap/build.py
	if command -v time >/dev/null 2>&1; then \
		time sudo tar -I 'zstd -19 -T0' --numeric-owner --xattrs --xattrs-include='*' -cf rootfs.tar.zst -C rootfs .; \
	else \
		sudo tar -I 'zstd -19 -T0' --numeric-owner --xattrs --xattrs-include='*' -cf rootfs.tar.zst -C rootfs .; \
	fi
	sudo python3 installer/build_iso.py rootfs.tar.zst

clean:
	sudo rm -rf rootfs rootfs.tar.zst *.iso
	sudo find . -type d -name '__pycache__' -exec rm -rf {} + 
	sudo find . -type f \( -name '.DS_Store' -o -name '._*' -o -name '*Zone.Identifier' \) -delete
