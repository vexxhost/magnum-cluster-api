#!/bin/bash -xe

# Copyright (c) 2024 VEXXHOST, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

# XXX(mnaser): This is a workaround for when Cluster API is tagged but not
#              released yet.
export GOPROXY=off

# Versions to test
CAPI_VERSION=${CAPI_VERSION:-v1.13.2}
CAPO_VERSION=${CAPO_VERSION:-v0.14.4}
ORC_VERSION=${ORC_VERSION:-v2.2.0}
CAAPH_VERSION=${CAAPH_VERSION:-v0.6.6}
CNI_PROVIDER_VERSION=${CNI_PROVIDER_VERSION:-v0.1.1}
CSR_APPROVER_VERSION=${CSR_APPROVER_VERSION:-v0.1.0}

# Install ORC
kubectl apply -f "https://github.com/k-orc/openstack-resource-controller/releases/download/${ORC_VERSION}/install.yaml"

# Install the `clusterctl` CLI
sudo curl -Lo /usr/local/bin/clusterctl https://github.com/kubernetes-sigs/cluster-api/releases/download/${CAPI_VERSION}/clusterctl-linux-amd64
sudo chmod +x /usr/local/bin/clusterctl

# Register `cluster-api-csr-approver` and `cluster-api-addon-provider-cni` as
# clusterctl add-on providers.
CLUSTERCTL_CONFIG=$(mktemp --suffix=.yaml)
cat <<EOF > ${CLUSTERCTL_CONFIG}
providers:
  - name: csr-approver
    type: AddonProvider
    url: https://github.com/vexxhost/cluster-api-csr-approver/releases/latest/addon-components.yaml
  - name: cni
    type: AddonProvider
    url: https://github.com/vexxhost/cluster-api-addon-provider-cni/releases/latest/addon-components.yaml
EOF

# Initialize the `clusterctl` CLI
export EXP_CLUSTER_RESOURCE_SET=true
export EXP_KUBEADM_BOOTSTRAP_FORMAT_IGNITION=true #Used by the kubeadm bootstrap provider
export EXP_RUNTIME_SDK=true
export CLUSTER_TOPOLOGY=true
clusterctl init \
  --config ${CLUSTERCTL_CONFIG} \
  --core cluster-api:${CAPI_VERSION} \
  --bootstrap kubeadm:${CAPI_VERSION} \
  --control-plane kubeadm:${CAPI_VERSION} \
  --infrastructure openstack:${CAPO_VERSION} \
  --addon helm:${CAAPH_VERSION} \
  --addon cni:${CNI_PROVIDER_VERSION} \
  --addon csr-approver:${CSR_APPROVER_VERSION}

# Wait for components to go up
kubectl -n capi-kubeadm-bootstrap-system rollout status deploy/capi-kubeadm-bootstrap-controller-manager
kubectl -n capi-kubeadm-control-plane-system rollout status deploy/capi-kubeadm-control-plane-controller-manager
kubectl -n capi-system rollout status deploy/capi-controller-manager
kubectl -n capo-system rollout status deploy/capo-controller-manager
kubectl -n caaph-system rollout status deploy/caaph-controller-manager
kubectl -n capi-cni-system rollout status deploy/capi-cni-controller-manager
kubectl -n capi-csr-approver-system rollout status deploy/capi-csr-approver-controller-manager

# Register the CNI lifecycle upgrade hooks with Cluster API
kubectl apply -f "https://github.com/vexxhost/cluster-api-addon-provider-cni/releases/download/${CNI_PROVIDER_VERSION}/extensionconfig.yaml"
kubectl wait --for=condition=Discovered extensionconfig/capi-cni --timeout=120s
