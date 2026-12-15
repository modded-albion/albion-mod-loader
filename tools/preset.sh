#!/bin/sh
# Configure, compile and test one preset on Linux. The compiler is clang-cl, and Wine runs the tests.
# Usage: tools/preset.sh [preset] [configure|compile|test|all]
set -eu
preset="${1:-linux-release}"
step="${2:-all}"
cd "$(dirname "$0")/.."
case "$step" in
configure | compile | test | all) ;;
*)
	echo "Unknown step: $step" >&2
	exit 1
	;;
esac
if [ "$step" = configure ] || [ "$step" = all ]; then cmake --preset "$preset"; fi
if [ "$step" = compile ] || [ "$step" = all ]; then cmake --build --preset "$preset"; fi
if [ "$step" = test ] || [ "$step" = all ]; then ctest --preset "$preset"; fi
