WEBMIN_FW_TCP_INCOMING = 22 80 443 12321

# Fab expands stage prerequisites while its makefile is included.
root.patched/deps/extra += tools/build-runtime tools/runtime-build.yml tools/stage-runtime tools/pin-plugin-revision.patch

include $(FAB_PATH)/common/mk/turnkey/nginx.mk
include $(FAB_PATH)/common/mk/turnkey.mk

# Generate the runtime outside the app source and overlay after source preflight.
define _discourse-runtime/pre
	@set -e; \
	if [ -n "$(SOURCE_BUNDLE_PREPARED)" ]; then \
		test -n "$(APP_SOURCE_NAME)"; \
		set -- --working-tree "$(CURDIR)" --prepared-source "$(SOURCE_BUNDLE_PREPARED)/usr/src/turnkey-$(APP_SOURCE_NAME)"; \
	elif [ -n "$(APP_SOURCE_PATHS)" ]; then \
		set -- --working-tree "$(CURDIR)" --tracked-paths "$(APP_SOURCE_PATHS)"; \
	elif git -C "$(CURDIR)" rev-parse --show-toplevel >/dev/null 2>&1; then \
		set -- --source "$(CURDIR)"; \
	else \
		echo 'ERROR: exported builds need a prepared app source snapshot or APP_SOURCE_PATHS' >&2; exit 1; \
	fi; \
	python3 "$(FAB_PATH)/common/tools/bundle-app-source.py" "$$@" --verify-build-inputs --input tools
	./tools/stage-runtime "$O" "$O/root.patched"
endef
define _discourse_newline


endef
root.patched/pre += $(_discourse_newline)$(_discourse-runtime/pre)
