WEBMIN_FW_TCP_INCOMING = 22 80 443 12321

include $(FAB_PATH)/common/mk/turnkey/nginx.mk
include $(FAB_PATH)/common/mk/turnkey.mk

# Generate the runtime outside the app source and overlay after source preflight.
root.patched/deps/extra += tools/build-runtime tools/runtime-build.yml
define _discourse-runtime/pre
	./tools/stage-runtime "$O" "$O/root.patched"
endef
define _discourse_newline


endef
root.patched/pre += $(_discourse_newline)$(_discourse-runtime/pre)
root.patched/deps/extra += tools/stage-runtime
