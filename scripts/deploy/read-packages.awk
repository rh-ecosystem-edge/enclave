# Read the direct package requirements from the Landing Zone resolver input.
/^packages:$/ { in_packages = 1; sections++; next }
/^[^[:space:]#]/ { in_packages = 0 }
!in_packages || /^[[:blank:]]*(#.*)?$/ { next }
/^  - [[:alnum:]][[:alnum:]_.+-]*(\*)?$/ { print $2; count++; next }
{ failed = 1; exit 1 }
END {
    if (failed || sections != 1 || !count) {
        print FILENAME ":" FNR ": expected a nonempty package list" > "/dev/stderr"
        exit 1
    }
}

