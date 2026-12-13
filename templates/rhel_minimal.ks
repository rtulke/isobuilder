# templates/rhel_minimal.ks
# Rocky Linux / AlmaLinux / Fedora — minimal unattended installation, SSH + sudo
#
# No installation source is named on purpose: Anaconda then uses the packages on
# the medium (minimal/DVD images) or the distribution's mirrors (boot/netinst images).

text
lang en_US.UTF-8
keyboard us
timezone Europe/Zurich --utc

network --bootproto=dhcp --activate --hostname=server

# Root login disabled — sudo via the user below
rootpw --lock
# WARNING: change the password before production use
user --name=sysadmin --groups=wheel --password=changeme --plaintext

firewall --enabled --service=ssh
selinux --enforcing

# WARNING: erases every disk the installer can see (not the installation medium)
zerombr
clearpart --all --initlabel
autopart --type=lvm

%packages
@core
openssh-server
%end

reboot
