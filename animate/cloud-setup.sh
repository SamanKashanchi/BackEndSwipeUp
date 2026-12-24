#!/bin/sh
# One-time Google Cloud setup for the locked-in animate job (run in Cloud Shell,
# project reel-swipe-app). Safe to run again: steps that already exist are skipped.
#
# What it makes:
#  1. animate-sandbox@  a service account with NO roles. The job runs as it, so the
#                       token any code can get from the metadata server can do nothing.
#  2. sandbox-net       a VPC with no Cloud NAT and a firewall that blocks all egress
#                       except Google's private API range (199.36.153.8/30, port 443).
#                       Private DNS sends *.googleapis.com and *.run.app there, so the
#                       job can reach swipeup-api and signed Storage URLs, nothing else.
#  3. swipeup-api       may sign Storage URLs (Token Creator on its own account) and
#                       keeps a request open up to 60 min (long Claude turns).
set -e
P=reel-swipe-app
R=us-central1
DEPLOYER=github-deployer@$P.iam.gserviceaccount.com
SA=animate-sandbox@$P.iam.gserviceaccount.com
PRIV=199.36.153.8,199.36.153.9,199.36.153.10,199.36.153.11
ok() { "$@" || echo "  ^ fine if it says it already exists"; }

gcloud config set project $P >/dev/null
gcloud services enable compute.googleapis.com dns.googleapis.com

echo "1/3 empty service account"
ok gcloud iam service-accounts create animate-sandbox --display-name="Animate sandbox (no rights)"
gcloud iam service-accounts add-iam-policy-binding $SA --member=serviceAccount:$DEPLOYER --role=roles/iam.serviceAccountUser --quiet >/dev/null

echo "2/3 network without internet"
ok gcloud compute networks create sandbox-net --subnet-mode=custom
ok gcloud compute networks subnets create sandbox-subnet --network=sandbox-net --region=$R --range=10.88.0.0/24 --enable-private-ip-google-access
gcloud compute networks subnets add-iam-policy-binding sandbox-subnet --region=$R --member=serviceAccount:$DEPLOYER --role=roles/compute.networkUser --quiet >/dev/null
ok gcloud compute firewall-rules create sandbox-deny-all --network=sandbox-net --direction=EGRESS --action=DENY --rules=all --destination-ranges=0.0.0.0/0 --priority=65000
ok gcloud compute firewall-rules create sandbox-allow-google --network=sandbox-net --direction=EGRESS --action=ALLOW --rules=tcp:443 --destination-ranges=199.36.153.8/30 --priority=1000
ok gcloud dns managed-zones create sandbox-googleapis --dns-name=googleapis.com. --visibility=private --networks=sandbox-net --description="animate sandbox: Google APIs over the private range"
ok gcloud dns record-sets create private.googleapis.com. --zone=sandbox-googleapis --type=A --ttl=300 --rrdatas=$PRIV
ok gcloud dns record-sets create "*.googleapis.com." --zone=sandbox-googleapis --type=CNAME --ttl=300 --rrdatas=private.googleapis.com.
ok gcloud dns managed-zones create sandbox-runapp --dns-name=run.app. --visibility=private --networks=sandbox-net --description="animate sandbox: swipeup-api over the private range"
ok gcloud dns record-sets create "*.run.app." --zone=sandbox-runapp --type=A --ttl=300 --rrdatas=$PRIV

echo "3/3 swipeup-api"
API_SA=$(gcloud run services describe swipeup-api --region $R --format='value(spec.template.spec.serviceAccountName)')
[ -n "$API_SA" ] || API_SA="$(gcloud projects describe $P --format='value(projectNumber)')-compute@developer.gserviceaccount.com"
gcloud iam service-accounts add-iam-policy-binding "$API_SA" --member="serviceAccount:$API_SA" --role=roles/iam.serviceAccountTokenCreator --quiet >/dev/null
gcloud run services update swipeup-api --region $R --timeout=3600 --quiet

echo "DONE. animate-sandbox has these project roles (should be none):"
gcloud projects get-iam-policy $P --flatten="bindings[].members" --filter="bindings.members:serviceAccount:$SA" --format="value(bindings.role)"
