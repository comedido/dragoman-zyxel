#!/usr/bin/env bash
# Install Dragoman and Portainer on a dedicated, unprivileged Proxmox LXC.
set -Eeuo pipefail

readonly DEPLOY=/opt/dragoman-zyxel
readonly TEMPLATE_STORE=local
readonly UPSTREAM_COMMIT=8ac81618e27599980edae3babb04e0a05194bb0d
repo=
ref=main
ct=
mode=install
work=

msg() { printf '%s\n' "$*"; }
die() { printf 'Error: %s\n' "$*" >&2; exit 1; }
guest() { pct exec "$ct" -- "$@"; }
compose() { guest docker compose --project-directory "$DEPLOY" "$@"; }

usage() {
    cat <<'HELP'
Run on the Proxmox node as root:
  bash install-proxmox-zyxel.sh [--repo GITHUB_GIT_URL] [--ref BRANCH_OR_TAG]
  bash install-proxmox-zyxel.sh --resume CTID [--repo GITHUB_GIT_URL] [--ref BRANCH_OR_TAG]
  bash install-proxmox-zyxel.sh --update CTID [--repo GITHUB_GIT_URL] [--ref BRANCH_OR_TAG]

The installer defaults to DHCP and a 24 GiB disk on the storage you select.
Use --resume only with a container created by this installer.
Use --update to rebuild just Dragoman, keeping its configuration and volumes.
For a private repo, git authenticates on the Proxmox host using your normal
SSH key or HTTPS credential prompt. The guest receives only agent sources.
HELP
}

prompt() {
    local label=$1 default=$2 value
    local display="$label"
    if [[ -n "$default" ]]; then display+=" [$default]"; fi
    read -r -p "$display: " value || return 1
    printf '%s\n' "${value:-$default}"
}

cleanup() {
    local result=$?
    if [[ -n "$work" ]]; then rm -rf -- "$work"; fi
    if (( result != 0 )) && [[ -n "$ct" ]]; then
        printf 'Container %s was kept. Inspect it with pct status %s.\n' "$ct" "$ct" >&2
        if [[ "$mode" != update ]]; then
            printf 'After correcting the error, run this installer again with --resume %s.\n' "$ct" >&2
        fi
    fi
}

stage_source() {
    local script_root
    script_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
    if [[ -n "$repo" ]]; then
        msg "Fetching $repo ($ref) on the Proxmox host."
        git clone --quiet --depth 1 --branch "$ref" -- "$repo" "$work/source"
    elif [[ -f "$script_root/../agent/zyxel.py" ]]; then
        mkdir "$work/source"
        cp -a "$script_root/../agent" "$work/source/agent"
    elif declare -F bundled_patch >/dev/null; then
        msg "Fetching upstream Dragoman and applying the bundled Zyxel patch."
        git clone --quiet https://github.com/wmcparla/dragoman.git "$work/source"
        git -C "$work/source" checkout --quiet --detach "$UPSTREAM_COMMIT"
        bundled_patch > "$work/zyxel.patch"
        git -C "$work/source" apply "$work/zyxel.patch"
    else
        die 'Run from the Zyxel checkout, or pass --repo with its Git URL.'
    fi
    [[ -s "$work/source/agent/zyxel.py" && -s "$work/source/agent/Dockerfile" ]] ||
        die 'The selected source does not contain the Dragoman Zyxel backend and Dockerfile.'
    grep -q 'from zyxel import ZyxelBackend' "$work/source/agent/dragoman.py" ||
        die 'The selected source does not register the Zyxel backend.'
}

create_ct() {
    local bridge storage size ip gateway network template
    bridge=$(prompt 'Proxmox management bridge' vmbr0)
    [[ "$bridge" =~ ^[a-zA-Z0-9._-]+$ ]] && [[ -d "/sys/class/net/$bridge/bridge" ]] ||
        die "Bridge $bridge does not exist on this node."
    pvesm status --content rootdir
    storage=$(prompt 'Container root storage' '')
    pvesm status --content rootdir | awk -v id="$storage" '$1 == id && $3 == "active" { found=1 } END { exit !found }' ||
        die "$storage is not active storage for container root directories. Run pvesm status --content rootdir."
    size=$(prompt 'Root disk size in GiB' 24)
    [[ "$size" =~ ^[1-9][0-9]{0,3}$ ]] || die 'Enter a positive whole number of GiB.'
    ip=$(prompt 'Container address (dhcp or IPv4/CIDR)' dhcp)
    if [[ "$ip" == dhcp ]]; then
        network="name=eth0,bridge=$bridge,ip=dhcp"
    else
        [[ "$ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}/([1-9]|[12][0-9]|3[0-2])$ ]] ||
            die 'Enter dhcp or an IPv4 address with prefix, such as 192.0.2.50/24.'
        gateway=$(prompt 'IPv4 gateway' '')
        [[ "$gateway" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || die 'Enter an IPv4 gateway.'
        network="name=eth0,bridge=$bridge,ip=$ip,gw=$gateway"
    fi

    msg 'Downloading the Debian 13 container template.'
    pveam update
    template=$(pveam available --section system |
        awk -v arch="$(dpkg --print-architecture)" '$2 ~ /^debian-13-standard_/ && $2 ~ ("_" arch "\\.tar") && !found++ { print $2 }')
    [[ -n "$template" ]] || die 'A Debian 13 template for this architecture was not found.'
    if ! pveam list "$TEMPLATE_STORE" | awk -v vol="$TEMPLATE_STORE:vztmpl/$template" '$1 == vol { found=1 } END { exit !found }'; then
        pveam download "$TEMPLATE_STORE" "$template"
    fi

    ct=$(pvesh get /cluster/nextid)
    [[ "$ct" =~ ^[0-9]+$ ]] || die 'Proxmox did not return a container ID.'
    pct create "$ct" "$TEMPLATE_STORE:vztmpl/$template" --hostname dragoman-zyxel --unprivileged 1 \
        --features nesting=1,keyctl=1 --cores 2 --memory 2048 --swap 512 --rootfs "$storage:$size" \
        --net0 "$network" --tags dragoman-zyxel
}

check_ct() {
    local config
    config=$(pct config "$ct")
    grep -Eq '^tags: ([^;]+;)*dragoman-zyxel(;|$)' <<<"$config" ||
        die "CT $ct is missing the installer tag."
    grep -Fxq 'unprivileged: 1' <<<"$config" || die "CT $ct is not unprivileged."
}

start_ct() {
    if [[ $(pct status "$ct") != 'status: running' ]]; then pct start "$ct"; fi
}

wait_for_ip() {
    local ip attempt
    for ((attempt=0; attempt<60; attempt++)); do
        ip=$(guest ip -4 -o addr show dev eth0 scope global 2>/dev/null |
            awk 'NR == 1 { split($4, a, "/"); print a[1] }' || true)
        if [[ -n "$ip" ]]; then printf '%s\n' "$ip"; return; fi
        sleep 2
    done
    die "CT $ct did not get an IPv4 address. Check the bridge, DHCP and the guest network gateway."
}

install_docker() {
    msg "Installing Docker Engine, Buildx and Compose inside CT $ct."
    guest bash -se <<'GUEST'
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends ca-certificates curl
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
. /etc/os-release
printf '%s\n' 'Types: deb' 'URIs: https://download.docker.com/linux/debian' "Suites: $VERSION_CODENAME" \
    'Components: stable' "Architectures: $(dpkg --print-architecture)" 'Signed-By: /etc/apt/keyrings/docker.asc' \
    > /etc/apt/sources.list.d/docker.sources
apt-get update
apt-get install -y --no-install-recommends docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
systemctl enable --now docker
docker version --format '{{.Server.Version}}'
docker compose version
docker run --rm hello-world
GUEST
}

start_portainer() {
    if guest docker container inspect portainer >/dev/null 2>&1; then
        guest docker start portainer >/dev/null
    else
        guest docker run -d --name portainer --restart unless-stopped --publish 9443:9443 \
            --volume /var/run/docker.sock:/var/run/docker.sock --volume portainer_data:/data portainer/portainer-ce:sts >/dev/null
    fi
    msg "Portainer setup: https://$ct_ip:9443"
}

check_inform() {
    local url=$1 result status type
    # An empty binary POST is rejected by the inform protocol without creating a device.
    if ! result=$(guest curl --silent --show-error --connect-timeout 5 --max-time 10 --output /dev/null \
        --write-out '%{http_code} %{content_type}' --header 'Content-Type: application/x-binary' \
        --header 'User-Agent: AirControl Agent v1.0' --data-binary '' -- "$url"); then
        printf 'CT %s could not connect or verify TLS for %s. Check VLAN routing, firewall and certificates.\n' "$ct" "$url" >&2
        return 1
    fi
    read -r status type <<<"$result"
    if [[ "$status" == 400 && "$type" != *html* && "$type" != *json* ]]; then
        msg "Inform probe: HTTP 400 at $url (expected for the empty POST)."
        return
    fi
    printf 'Unexpected inform response from %s: HTTP %s, %s. Check that the URL handles device POSTs.\n' "$url" "$status" "${type:-no content type}" >&2
    return 1
}

configure_dragoman() {
    local old_url old_zyxel_host inform_url password zyxel_host mac
    guest install -d -m 0700 "$DEPLOY"
    old_url=$(guest sed -n 's/^INFORM_URL=//p' "$DEPLOY/settings.env" 2>/dev/null || true)
    inform_url=$(prompt 'UniFi inform URL (for example http://192.0.2.10:8080/inform)' "$old_url")
    [[ "$inform_url" =~ ^https?://[A-Za-z0-9.-]+(:[0-9]+)?/inform$ ]] ||
        die 'Use an HTTP(S) URL ending in /inform with a host and optional port.'
    check_inform "$inform_url" || die 'The inform endpoint did not pass the probe from the container.'
    old_zyxel_host=$(guest sed -n 's/^ZYXEL_HOST=//p' "$DEPLOY/settings.env" 2>/dev/null || true)
    zyxel_host=$(prompt 'Zyxel HTTPS management address' "$old_zyxel_host")
    [[ "$zyxel_host" =~ ^[A-Za-z0-9.-]+$ ]] || die 'Enter a Zyxel IPv4 address or host name.'
    # This unauthenticated diagnostic checks reachability only. Dragoman pins HTTPS itself.
    guest curl --silent --show-error --insecure --connect-timeout 5 --max-time 10 --output /dev/null -- "https://$zyxel_host/" ||
        die "CT $ct cannot reach Zyxel HTTPS at $zyxel_host:443."
    if guest test -s "$DEPLOY/zyxel-password"; then
        read -r -s -p 'Zyxel web password (Enter keeps the saved one): ' password
    else
        read -r -s -p 'Zyxel web password: ' password
    fi
    printf '\n'
    if [[ -n "$password" ]]; then
        printf '%s\n' "$password" | guest bash -ec 'umask 077; f=$(mktemp "$1/.password.XXXXXX"); cat > "$f"; chown 1000:1000 "$f"; chmod 0400 "$f"; mv -fT -- "$f" "$1/zyxel-password"' _ "$DEPLOY"
    fi
    unset password
    guest test -s "$DEPLOY/zyxel-password" || die 'Enter a nonempty password.'

    mac=$(guest sed -n 's/^DEVICE_MAC=//p' "$DEPLOY/settings.env" 2>/dev/null || true)
    if [[ -z "$mac" ]]; then mac=$(od -An -N3 -tx1 /dev/urandom | xargs printf '74:83:c2:%s:%s:%s'); fi
    printf '%s\n' 'DEVICE_BACKEND=zyxel' 'DEVICE_HOSTNAME=zyxel-xgs1250-12' 'DEVICE_MODEL=USXG' \
        'DEVICE_MODEL_DISPLAY=US-16-XG' "DEVICE_MAC=$mac" 'DEVICE_SSH_PORT=2222' \
        "ZYXEL_HOST=$zyxel_host" "INFORM_URL=$inform_url" |
        guest bash -ec 'umask 077; settings="$1/settings.env"; staged=$(mktemp "$1/.settings.XXXXXX"); cat > "$staged"; if [[ -f "$settings" ]]; then sed -nE "/^ZYXEL_(UPLINK(_PEER_(MAC|PORT)|_SNMP_(HOST|IFINDEX|COMMUNITY))?|INFORM_INTERVAL)=/p" "$settings" >> "$staged"; fi; mv -fT -- "$staged" "$settings"' _ "$DEPLOY"
    if [[ -n "$old_url" && "$old_url" != "$inform_url" ]]; then
        msg 'Existing adoption state may retain the prior inform URL. Check the running agent logs after startup.'
    fi
    msg "UniFi device identity: $mac"
}

configure_adoption_socket() {
    # Port 22 belongs to the LXC socket. The non-root Docker service listens on 2222.
    guest test -x /usr/lib/systemd/systemd-socket-proxyd || die 'systemd-socket-proxyd is missing in the LXC.'
    guest bash -ec 'systemctl list-unit-files ssh.service ssh.socket --no-legend | awk '"'"'$1 == "ssh.service" || $1 == "ssh.socket" {print $1}'"'"' | xargs -r systemctl disable --now'
    guest tee /etc/systemd/system/dragoman-adoption.socket >/dev/null <<'SOCKET'
[Unit]
Description=UniFi device adoption socket for Dragoman
[Socket]
ListenStream=0.0.0.0:22
[Install]
WantedBy=sockets.target
SOCKET
    guest tee /etc/systemd/system/dragoman-adoption.service >/dev/null <<'SERVICE'
[Unit]
Description=Forward UniFi device adoption to Dragoman
[Service]
ExecStart=/usr/lib/systemd/systemd-socket-proxyd 127.0.0.1:2222
DynamicUser=yes
NoNewPrivileges=yes
SERVICE
    guest systemctl daemon-reload
    guest systemctl enable --now dragoman-adoption.socket
}

write_compose() {
    guest tee "$DEPLOY/compose.yaml" >/dev/null <<'YAML'
name: dragoman-zyxel
services:
  dragoman:
    image: dragoman-zyxel:local
    entrypoint:
      - /bin/sh
      - -ec
      - IFS= read -r ZYXEL_PW < /run/secrets/zyxel_password; export ZYXEL_PW; exec python /app/dragoman.py
    network_mode: host
    env_file: settings.env
    read_only: true
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    restart: unless-stopped
    secrets: [zyxel_password]
    volumes:
      - state:/state
    logging:
      driver: local
secrets:
  zyxel_password:
    file: ./zyxel-password
volumes:
  state:
YAML
}

deploy_dragoman() {
    # Stream only the Docker build context. The checkout and Git credentials stay on the node.
    tar -C "$work/source/agent" --exclude='__pycache__' --exclude='*.pyc' -cf - . |
        guest docker build --pull --tag dragoman-zyxel:local -
    write_compose
    compose config --quiet
    guest sed -i 's/^DEVICE_SSH_PORT=.*/DEVICE_SSH_PORT=2222/' "$DEPLOY/settings.env"
    compose up -d --no-build dragoman
    configure_adoption_socket
    compose ps
    msg "Dragoman logs: pct exec $ct -- docker compose --project-directory $DEPLOY logs -f dragoman"
}

main() {
    while (( $# )); do
        case "$1" in
            --help|-h) usage; return ;;
            --repo) [[ $# -ge 2 && -n "$2" ]] || die '--repo needs a GitHub URL'; repo=$2; shift 2 ;;
            --ref) [[ $# -ge 2 && -n "$2" ]] || die '--ref needs a branch or tag'; ref=$2; shift 2 ;;
            --resume|--update)
                [[ "$mode" == install && $# -ge 2 && "$2" =~ ^[0-9]+$ ]] || die "$1 needs one numeric CT ID"
                mode=${1#--}; ct=$2; shift 2 ;;
            *) die "Unknown option: $1" ;;
        esac
    done
    (( EUID == 0 )) || die 'Run this script as root on the Proxmox node.'
    for utility in pct pvesh pvesm pveam; do
        command -v "$utility" >/dev/null || die "Missing $utility. Run this on a Proxmox node."
    done
    if [[ -n "$repo" && ! "$repo" =~ ^(https://github\.com/|git@github\.com:)[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
        die 'Use a GitHub HTTPS or SSH repository URL without embedded credentials.'
    fi
    if ! command -v git >/dev/null; then
        msg 'Installing Git on the Proxmox node to fetch source code.'
        apt-get update
        apt-get install -y --no-install-recommends git
    fi
    trap cleanup EXIT
    work=$(mktemp -d)
    stage_source
    if [[ "$mode" == install ]]; then create_ct; else check_ct; fi
    start_ct
    local ct_ip
    ct_ip=$(wait_for_ip)
    msg "Container $ct acquired $ct_ip."
    if [[ "$mode" == update ]]; then
        guest test -s "$DEPLOY/settings.env" || die 'Dragoman is not configured. Run with --resume first.'
        guest test -s "$DEPLOY/zyxel-password" || die 'Dragoman password is missing. Run with --resume first.'
    else
        install_docker
        pct set "$ct" --onboot 1
        start_portainer
        configure_dragoman
    fi
    deploy_dragoman
    msg 'Open UniFi Network > UniFi Devices and adopt the new Dragoman device after it appears.'
}

main "$@"
