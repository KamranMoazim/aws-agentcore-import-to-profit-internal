#!/usr/bin/env bash
# Day 27: send the committed tree to the eval gate. DEPLOY=true lets the gate run cdk deploy
# after the eval set passes; without it the build only scores.
#   scripts/release_gate.sh            score only
#   DEPLOY=true scripts/release_gate.sh
set -euo pipefail
cd "$(dirname "$0")/.."
bucket=$(aws cloudformation describe-stack-resources --stack-name TrueMarginEvals \
  --query "StackResources[?ResourceType=='AWS::S3::Bucket'].PhysicalResourceId" --output text)
zip=$(mktemp -d)/source.zip
git archive --format=zip -o "$zip" HEAD
aws s3 cp "$zip" "s3://$bucket/truemargin/source.zip"
aws codebuild start-build --project-name truemargin-eval-gate \
  --environment-variables-override "name=DEPLOY,value=${DEPLOY:-false},type=PLAINTEXT" \
  --query "build.id" --output text
