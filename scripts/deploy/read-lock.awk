# Read RPM records from the generated v1 lockfile for RHEL 10 x86_64.
function fail(message) {
    print FILENAME ":" FNR ": " message > "/dev/stderr"
    failed = 1
    exit 1
}

function emit_package(    name, evr, arch, filename, channel, checksum) {
    if (!("url" in item))
        return

    name = item["name"]
    evr = item["evr"]
    checksum = item["checksum"]
    if (name !~ /^[[:alnum:]][[:alnum:]_.+-]*$/ ||
        evr !~ /^([0-9]+:)?[[:alnum:]_.+~^]+-[[:alnum:]_.+~^]+$/)
        fail("invalid package name or version")
    if (length(checksum) != 71 || checksum !~ /^sha256:[0-9a-f]+$/)
        fail("missing or invalid SHA-256 checksum for " name)
    if (item["size"] !~ /^[1-9][0-9]*$/)
        fail("missing or invalid size for " name)
    if (name in seen)
        fail("duplicate package " name)

    channel = item["repoid"]
    sub(/^rhel-10-for-x86_64-/, "", channel)
    sub(/-rpms$/, "", channel)
    if (item["repoid"] != "rhel-10-for-x86_64-" channel "-rpms" ||
        (channel != "baseos" && channel != "appstream"))
        fail("unsupported repository for " name)
    if (index(item["url"], "https://cdn.redhat.com/content/dist/rhel10/10/x86_64/" channel "/os/") != 1)
        fail("invalid package URL for " name)

    filename = item["url"]
    sub(/^.*\//, "", filename)
    if (filename !~ /\.rpm$/)
        fail("expected a binary RPM for " name)
    sub(/\.rpm$/, "", filename)
    arch = filename
    sub(/^.*\./, "", arch)
    if (arch != "x86_64" && arch != "noarch")
        fail("unsupported package architecture for " name)
    if (evr !~ /:/)
        evr = "0:" evr
    if (filename != name "-" substr(evr, index(evr, ":") + 1) "." arch)
        fail("package URL does not match the locked version of " name)

    print name, evr, arch, item["repoid"], substr(checksum, 8)
    seen[name] = 1
    count++
    delete item
}

BEGIN {
    OFS = "\t"
    split("---|lockfileVersion: 1|lockfileVendor: redhat|arches:|- arch: x86_64|  packages:", header, "[|]")
}

/^[[:blank:]]*$/ { next }

header_line < 6 {
    if ($0 != header[++header_line])
        fail("unexpected v1 lockfile header")
    next
}

/^  - url: https:\/\/[^[:space:]]+$/ && !trailer {
    emit_package()
    item["url"] = substr($0, length("  - url: ") + 1)
    next
}

/^    (repoid|size|checksum|name|evr|sourcerpm): [^[:space:]]+$/ && ("url" in item) {
    key = $1
    sub(/:$/, "", key)
    if (key in item)
        fail("duplicate " key " in package entry")
    item[key] = $2
    next
}

/^  (source|module_metadata): \[\]$/ {
    emit_package()
    if ($1 in empty_sections)
        fail("duplicate " $1 " section")
    trailer = 1
    empty_sections[$1] = 1
    next
}

{ fail("unexpected RPM lockfile line") }

END {
    if (failed)
        exit 1
    emit_package()
    if (!count)
        fail("no locked RPMs")
}

