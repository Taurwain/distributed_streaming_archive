#!/bin/bash
set -eu
export HOME=$PWD/home TMPDIR=$PWD/tmp XDG_CACHE_HOME=$PWD/cache
export FONTCONFIG_FILE=$PWD/fonts.conf SAL_USE_VCLPLUGIN=svp LD_LIBRARY_PATH=$PWD/lo/usr/lib
mkdir -p "$HOME"
"$PWD/lo/usr/lib/libreoffice/program/soffice" "-env:UserInstallation=file://$PWD/profile" --headless --nologo --norestore --convert-to pdf --outdir "$(dirname "$1")" "$1"
