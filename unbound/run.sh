#!/usr/bin/with-contenv bashio
# shellcheck shell=bash
set -e
set -o pipefail

bashio::log.level "$(bashio::config 'log_level')"
bashio::log.info "Starting Unbound DNS resolver ($(bashio::app.version))..."

CUSTOM_CONFIG_PATH="/config/unbound.conf"
BLOCKLISTS_FILE="/data/blocklists.json"
BLOCKLIST_CONF="/etc/unbound/blocklist.conf"
WHITELIST_FILE="/data/whitelist.json"
LOCAL_RECORDS_FILE="/data/local_records.json"

# Initialize blocklists file if it doesn't exist
init_blocklists() {
    if [ ! -f "${BLOCKLISTS_FILE}" ]; then
        echo "[]" > "${BLOCKLISTS_FILE}"
        bashio::log.info "Initialized empty blocklists file"
    fi
}

# Download and apply blocklists
apply_blocklists() {
    bashio::log.info "Processing blocklists..."

    if [ ! -f "${BLOCKLISTS_FILE}" ]; then
        # No blocklists configured, write empty conf
        : > "${BLOCKLIST_CONF}"
        return
    fi

    local count
    count=$(jq '. | length' "${BLOCKLISTS_FILE}")
    if [ "${count}" = "0" ]; then
        bashio::log.info "No blocklists configured"
        : > "${BLOCKLIST_CONF}"
        return
    fi

    local max_bytes max_domains max_aggregate_bytes
    if jq -e '.allow_large_blocklists == true' /data/config.json >/dev/null 2>&1; then
        max_bytes=67108864
        max_domains=3000000
        max_aggregate_bytes=268435456
        bashio::log.warning "Expert mode enabled: allowing blocklists up to 64 MiB and 3,000,000 domains"
    else
        max_bytes=10485760
        max_domains=500000
        max_aggregate_bytes=67108864
    fi

    local tmpfile parsed_sources
    tmpfile=$(mktemp)
    parsed_sources=0

    for i in $(seq 0 $((count - 1))); do
        local url
        url=$(jq -r ".[$i]" "${BLOCKLISTS_FILE}")
        bashio::log.info "  Downloading blocklist: ${url}"

        local parsed_file
        parsed_file=$(mktemp)

        if curl -fsS --max-time 30 --max-filesize "${max_bytes}" --proto '=http,https' -- "${url}" \
            | python3 /web/blocklist_parser.py parse \
                --max-domains "${max_domains}" --output "${parsed_file}"; then
            local aggregate_size parsed_size
            aggregate_size=$(wc -c < "${tmpfile}")
            parsed_size=$(wc -c < "${parsed_file}")
            if [ $((aggregate_size + parsed_size)) -le "${max_aggregate_bytes}" ]; then
                cat "${parsed_file}" >> "${tmpfile}"
                parsed_sources=$((parsed_sources + 1))
            else
                bashio::log.warning "  Combined parsed blocklists exceed the temporary-data limit"
            fi
        else
            bashio::log.warning "  Failed to download or parse: ${url}"
        fi

        rm -f "${parsed_file}"
    done

    if [ "${parsed_sources}" = "0" ]; then
        rm -f "${tmpfile}"
        if [ ! -f "${BLOCKLIST_CONF}" ]; then
            : > "${BLOCKLIST_CONF}"
        fi
        bashio::log.warning "No blocklists could be applied; keeping existing rules"
        return
    fi

    local blocked compiled_file
    compiled_file=$(mktemp "${BLOCKLIST_CONF}.XXXXXX")
    if blocked=$(python3 /web/blocklist_parser.py compile \
        --max-domains "${max_domains}" \
        --output "${compiled_file}" \
        --whitelist "${WHITELIST_FILE}" \
        "${tmpfile}"); then
        mv "${compiled_file}" "${BLOCKLIST_CONF}"
    else
        rm -f "${compiled_file}" "${tmpfile}"
        if [ ! -f "${BLOCKLIST_CONF}" ]; then
            : > "${BLOCKLIST_CONF}"
        fi
        bashio::log.warning "Blocklist compilation failed; keeping existing rules"
        return
    fi
    rm -f "${tmpfile}"

    bashio::log.info "Blocklists applied: ${blocked} domains blocked"
}

# Initialize local records file if it doesn't exist
init_local_records() {
    if [ ! -f "${LOCAL_RECORDS_FILE}" ]; then
        echo "[]" > "${LOCAL_RECORDS_FILE}"
        bashio::log.info "Initialized empty local records file"
    fi

    # Write local_records.conf from JSON
    local rec_count
    rec_count=$(jq '. | length' "${LOCAL_RECORDS_FILE}")
    if [ "${rec_count}" != "0" ]; then
        bashio::log.info "Writing ${rec_count} local DNS record(s)..."
        for i in $(seq 0 $((rec_count - 1))); do
            local hostname ip
            hostname=$(jq -r ".[$i].hostname" "${LOCAL_RECORDS_FILE}")
            ip=$(jq -r ".[$i].ip" "${LOCAL_RECORDS_FILE}")
            bashio::log.info "  ${hostname} -> ${ip}"
        done
    fi

    python3 /web/config_gen.py --generate-local-records
}

# Update root hints (fallback to bundled copy on failure)
bashio::log.info "Updating root hints..."
if curl -sS --max-time 15 -o /etc/unbound/root.hints.tmp \
    https://www.internic.net/domain/named.root 2>/dev/null; then
    mv /etc/unbound/root.hints.tmp /etc/unbound/root.hints
    bashio::log.info "Root hints updated"
else
    rm -f /etc/unbound/root.hints.tmp
    bashio::log.warning "Failed to update root hints, using bundled copy"
fi

# Seed config.json from options.json on first run
python3 /web/config_gen.py --seed-if-needed

# Start Valkey if persistent cache is enabled
if jq -e '.persistent_cache == true' /data/config.json >/dev/null 2>&1; then
    VALKEY_MAXMEM=$(jq -r '.persistent_cache_size // 32' /data/config.json)
    bashio::log.info "Starting Valkey for persistent DNS cache (${VALKEY_MAXMEM}MB)..."
    mkdir -p /data/valkey
    # Do not let a Valkey startup failure take down the whole addon (set -e):
    # config_gen.py only enables cachedb when the socket exists.
    valkey-server \
        --unixsocket /var/run/valkey.sock \
        --unixsocketperm 700 \
        --port 0 \
        --dir /data/valkey \
        --save "300 1" \
        --maxmemory "${VALKEY_MAXMEM}mb" \
        --maxmemory-policy allkeys-lru \
        --daemonize yes \
        --loglevel warning \
        --ignore-warnings ARM64-COW-BUG \
        || bashio::log.warning "valkey-server exited with an error"
    # Wait for socket to appear
    for i in $(seq 1 10); do
        [ -S /var/run/valkey.sock ] && break
        sleep 0.5
    done
    if [ -S /var/run/valkey.sock ]; then
        bashio::log.info "Valkey started on /var/run/valkey.sock"
    else
        bashio::log.error "Valkey failed to start; persistent cache disabled"
    fi
fi

# Check custom_config from config.json
CUSTOM_CONFIG_WARNING="/data/custom_config_warning.txt"
USE_CUSTOM=false
if jq -e '.custom_config == true' /data/config.json >/dev/null 2>&1; then
    bashio::log.info "Custom config mode enabled"

    if [ ! -f "${CUSTOM_CONFIG_PATH}" ]; then
        bashio::log.warning "Custom config enabled but ${CUSTOM_CONFIG_PATH} not found!"
        bashio::log.warning "Place your unbound.conf at the host path /addon_configs/<slug>/unbound.conf"
        bashio::log.warning "Falling back to web UI configuration..."
        echo "Custom config file not found at ${CUSTOM_CONFIG_PATH}. Falling back to web UI configuration." \
            > "${CUSTOM_CONFIG_WARNING}"
    else
        bashio::log.info "Using custom config from ${CUSTOM_CONFIG_PATH}"
        cp "${CUSTOM_CONFIG_PATH}" /etc/unbound/unbound.conf

        bashio::log.info "Validating custom configuration..."
        CHECKCONF_OUTPUT=$(unbound-checkconf /etc/unbound/unbound.conf 2>&1) || true
        if echo "${CHECKCONF_OUTPUT}" | grep -q "^unbound-checkconf: no errors"; then
            USE_CUSTOM=true
            rm -f "${CUSTOM_CONFIG_WARNING}"
        else
            bashio::log.warning "Custom config failed validation!"
            bashio::log.warning "Falling back to web UI configuration..."
            echo "Custom config failed validation: ${CHECKCONF_OUTPUT}" \
                > "${CUSTOM_CONFIG_WARNING}"
        fi
    fi
else
    rm -f "${CUSTOM_CONFIG_WARNING}"
fi

if [ "${USE_CUSTOM}" = "false" ]; then
    # Generated config mode: prepare include targets before --generate so the
    # built-in validate-with-overlay-fallback step in config_gen.py sees them.
    init_blocklists
    apply_blocklists
    init_local_records
    [ -f /data/stub_zones.json ] || echo '[]' > /data/stub_zones.json

    bashio::log.info "Generating and validating Unbound configuration..."
    if ! python3 /web/config_gen.py --generate; then
        bashio::log.warning "Full config failed validation — retrying without persistent cache..."
        # Kill Valkey and remove socket so config_gen sees cachedb_on=False
        pkill valkey-server 2>/dev/null || true
        rm -f /var/run/valkey.sock
        if ! python3 /web/config_gen.py --generate; then
            bashio::log.error "Generated config also failed — falling back to emergency forwarder"
            cat > /etc/unbound/unbound.conf <<EMERGENCY
server:
    interface: 0.0.0.0
    port: 53
    do-daemonize: no
    username: ""
    chroot: ""
    access-control: 0.0.0.0/0 allow
    logfile: ""
    verbosity: 1
forward-zone:
    name: "."
    forward-addr: 8.8.8.8
    forward-addr: 8.8.4.4
EMERGENCY
            EMERGENCY_MODE=true
        fi
    fi

    if [ -f /data/overlay_warning.txt ]; then
        bashio::log.warning "Overlay disabled — see web UI banner for details."
    fi
fi

if [ "${EMERGENCY_MODE:-}" = "true" ]; then
    bashio::log.warning "Running in EMERGENCY MODE — forwarding all queries to 8.8.8.8"
    bashio::log.warning "Check addon logs and update to fix the underlying config issue."
else
    bashio::log.info "Configuration valid. Starting Unbound..."
fi

# Ensure query log exists and is writable by any user (for custom config mode)
(umask 000; touch /data/unbound_queries.log)

# Start web UI in background
bashio::log.info "Starting web UI on port 2137..."
INGRESS_PATH=$(bashio::app.ingress_entry) \
    python3 /web/app.py &

# Dismiss any pending restart notification (we just restarted)
curl -s -X POST \
    -H "Authorization: Bearer ${SUPERVISOR_TOKEN}" \
    -H "Content-Type: application/json" \
    -d '{"notification_id":"unbound_restart_required"}' \
    http://supervisor/core/api/services/persistent_notification/dismiss \
    >/dev/null 2>&1 || true

# Run unbound in foreground
exec unbound -d -c /etc/unbound/unbound.conf
