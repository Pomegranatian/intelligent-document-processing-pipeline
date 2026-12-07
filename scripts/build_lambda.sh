#!/usr/bin/env bash
# Build the Lambda deployment package: build/lambda.zip
# Dependencies are installed as Linux (manylinux, x86_64) wheels for Python 3.12, because Lambda
# runs on Linux and some packages (pydantic-core, pypdfium2, pillow) contain compiled code.
# boto3 is already provided by the Lambda runtime, so it is not bundled.
# Local only: makes no AWS calls.
set -euo pipefail
cd "$(dirname "$0")/.."

rm -rf build/lambda build/lambda.zip
mkdir -p build/lambda

uv pip install --quiet \
  --target build/lambda \
  --python-version 3.12 \
  --python-platform x86_64-manylinux2014 \
  --only-binary :all: \
  "pydantic>=2.8" "python-dotenv>=1.0" "pillow>=10.4" "pypdfium2>=4.30"

cp -R src build/lambda/src
find build/lambda -name "__pycache__" -type d -prune -exec rm -rf {} +

(cd build/lambda && zip -qr ../lambda.zip .)
echo "built build/lambda.zip ($(du -h build/lambda.zip | cut -f1))"
