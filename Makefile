
.PHONY: all build clean

all: build

build:
	sudo python3 builder/build.py
	time sudo XZ_OPT=-9e -T0 tar -cJf rootfs.tar.xz -C rootfs . || sudo XZ_OPT=-9e -T0 tar -cJf rootfs.tar.xz -C rootfs .
	sudo python3 installer/build_iso.py rootfs.tar.xz

clean:
	sudo rm -rf rootfs rootfs.tar.xz *.iso
	sudo find . -type d -name '__pycache__' -exec rm -rf {} + 
	sudo find . -type f \( -name '.DS_Store' -o -name '._*' -o -name '*Zone.Identifier' \) -delete
