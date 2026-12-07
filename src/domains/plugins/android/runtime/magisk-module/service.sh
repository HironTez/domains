#!/system/bin/sh
# Magisk late_start service: /data is decrypted and mounted.
# SELinux: the kernel's loop worker must read/write the domain images (domains_image_file).
magiskpolicy --live "type domains_image_file" "typeattribute domains_image_file file_type" \
  "allow kernel domains_image_file file { read write getattr open }"
mkdir -p /data/domains/.runtime/log
{ echo "== boot $(date)"; sh /data/domains/.runtime/runtime.sh boot; } >> /data/domains/.runtime/log/boot.log 2>&1
