#!/usr/bin/env bash
# Create the offsite bucket and the upload-only user freddy signs in as.
# Run it once in AWS CloudShell, signed in as an administrator, so no
# administrator key ever sits on a server. Safe to run again.
#
# Usage: offsite-s3-setup.sh BUCKET [REGION]        (default region ca-central-1)

set -euo pipefail

BUCKET="${1:?usage: offsite-s3-setup.sh BUCKET [REGION]}"
REGION="${2:-ca-central-1}"
IAM_USER=freddy-offsite
# CloudShell presets AWS_REGION; AWS CLI v1 reads only the other name.
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION" AWS_PAGER=""

if ! aws s3api head-bucket --bucket "$BUCKET" 2>/dev/null; then
  # us-east-1 is the one region that refuses to be named here.
  if [ "$REGION" = us-east-1 ]; then
    aws s3api create-bucket --bucket "$BUCKET"
  else
    aws s3api create-bucket --bucket "$BUCKET" --create-bucket-configuration "LocationConstraint=$REGION"
  fi
fi

aws s3api put-public-access-block --bucket "$BUCKET" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true

# With versioning, overwriting an object keeps the old one. That is what stops
# freddy's key, which may overwrite, from destroying history.
aws s3api put-bucket-versioning --bucket "$BUCKET" --versioning-configuration Status=Enabled

# Nightly archives: 90 days. Photo and file archives: kept, replaced versions
# for 180 days (Deep Archive bills 180 days whatever you do).
aws s3api put-bucket-lifecycle-configuration --bucket "$BUCKET" --lifecycle-configuration '{
  "Rules": [
    {"ID": "tier1", "Status": "Enabled", "Filter": {"Prefix": "tier1/"},
     "Expiration": {"Days": 90}, "NoncurrentVersionExpiration": {"NoncurrentDays": 90}},
    {"ID": "tier2", "Status": "Enabled", "Filter": {"Prefix": "tier2/"},
     "NoncurrentVersionExpiration": {"NoncurrentDays": 180}},
    {"ID": "unfinished-uploads", "Status": "Enabled", "Filter": {"Prefix": ""},
     "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7}}
  ]}' >/dev/null

aws iam get-user --user-name "$IAM_USER" >/dev/null 2>&1 || aws iam create-user --user-name "$IAM_USER" >/dev/null
aws iam put-user-policy --user-name "$IAM_USER" --policy-name upload-only --policy-document "{
  \"Version\": \"2012-10-17\",
  \"Statement\": [
    {\"Effect\": \"Allow\", \"Action\": \"s3:ListBucket\", \"Resource\": \"arn:aws:s3:::$BUCKET\"},
    {\"Effect\": \"Allow\", \"Action\": [\"s3:PutObject\", \"s3:AbortMultipartUpload\"], \"Resource\": \"arn:aws:s3:::$BUCKET/*\"}
  ]}"

echo "Bucket $BUCKET ($REGION) and user $IAM_USER are ready."
echo "Make its key with:  aws iam create-access-key --user-name $IAM_USER"
echo "and type it into:   aws configure --profile offsite   (on freddy, region $REGION)"
