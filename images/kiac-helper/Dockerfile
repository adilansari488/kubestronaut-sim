FROM alpine:3.25
ARG KUBECTL_VERSION=v1.37.1
ARG HELM_VERSION=v3.22.0
ARG METRICS_SERVER_VERSION=v0.9.2
ARG CALICO_VERSION=v3.33.0
ARG INGRESS_NGINX_VERSION=controller-v1.15.1
ARG NGF_VERSION=2.6.7
ARG NGF_IMAGE=ghcr.io/nginx/nginx-gateway-fabric:2.6.7@sha256:1b5f8131482557bbcdcca9ad05984b4465bd6cc59db719e18bb26dad169cc30b
ARG NGF_NGINX_IMAGE=ghcr.io/nginx/nginx-gateway-fabric/nginx:2.6.7@sha256:65214232cf226e57195dbf49eb3d77e8d6e230c878448992cfcb43dfcd320ba6
ARG GATEWAY_API_VERSION=v1.5.1
ARG KUBE_UPGRADE_VERSION=v1.37.1
ARG ETCD_VERSION=v3.7.2
ARG NODE_IMAGE=kindest/node:v1.37.0
ARG AUX_NODE_IMAGE=kindest/node:v1.36.4

RUN apk add --no-cache bash curl jq yq-go openssh-client openssl socat python3 busybox-extras ca-certificates

COPY fetch.sh checksums.txt /opt/fetch/
RUN sed -i 's/\r$//' /opt/fetch/* && chmod +x /opt/fetch/fetch.sh
RUN ARCH=$(uname -m); case "$ARCH" in x86_64) ARCH=amd64 ;; aarch64) ARCH=arm64 ;; esac \
    && /opt/fetch/fetch.sh "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${ARCH}/kubectl" /usr/local/bin/kubectl \
    && /opt/fetch/fetch.sh "https://get.helm.sh/helm-${HELM_VERSION}-linux-${ARCH}.tar.gz" /tmp/helm.tar.gz \
    && tar xzf /tmp/helm.tar.gz -C /tmp && rm /tmp/helm.tar.gz \
    && mv /tmp/linux-${ARCH}/helm /usr/local/bin/helm \
    && chmod +x /usr/local/bin/kubectl /usr/local/bin/helm

RUN ARCH=$(uname -m); case "$ARCH" in x86_64) ARCH=amd64 ;; aarch64) ARCH=arm64 ;; esac \
    && mkdir -p /opt/sim/pkg \
    && /opt/fetch/fetch.sh "https://dl.k8s.io/release/${KUBE_UPGRADE_VERSION}/bin/linux/${ARCH}/kubeadm" /opt/sim/pkg/kubeadm \
    && /opt/fetch/fetch.sh "https://dl.k8s.io/release/${KUBE_UPGRADE_VERSION}/bin/linux/${ARCH}/kubelet" /opt/sim/pkg/kubelet \
    && /opt/fetch/fetch.sh "https://dl.k8s.io/release/${KUBE_UPGRADE_VERSION}/bin/linux/${ARCH}/kubectl" /opt/sim/pkg/kubectl \
    && /opt/fetch/fetch.sh "https://github.com/etcd-io/etcd/releases/download/${ETCD_VERSION}/etcd-${ETCD_VERSION}-linux-${ARCH}.tar.gz" /tmp/etcd.tar.gz \
    && tar xzf /tmp/etcd.tar.gz -C /tmp && rm /tmp/etcd.tar.gz \
    && mv "/tmp/etcd-${ETCD_VERSION}-linux-${ARCH}/etcdctl" "/tmp/etcd-${ETCD_VERSION}-linux-${ARCH}/etcdutl" /opt/sim/pkg/ \
    && chmod +x /opt/sim/pkg/kubeadm /opt/sim/pkg/kubelet /opt/sim/pkg/kubectl /opt/sim/pkg/etcdctl /opt/sim/pkg/etcdutl

RUN printf '%s' "${NODE_IMAGE}" > /opt/sim/node-image \
    && printf '%s' "${AUX_NODE_IMAGE}" > /opt/sim/aux-node-image \
    && printf '%s\n%s\n' "${NGF_IMAGE}" "${NGF_NGINX_IMAGE}" > /opt/sim/gateway-images.txt \
    && printf 'registry.k8s.io/kube-apiserver:%s\nregistry.k8s.io/kube-controller-manager:%s\nregistry.k8s.io/kube-scheduler:%s\nregistry.k8s.io/kube-proxy:%s\n' \
       "${KUBE_UPGRADE_VERSION}" "${KUBE_UPGRADE_VERSION}" "${KUBE_UPGRADE_VERSION}" "${KUBE_UPGRADE_VERSION}" \
       > /opt/sim/upgrade-images.txt

RUN mkdir -p /opt/sim \
    && /opt/fetch/fetch.sh "https://raw.githubusercontent.com/projectcalico/calico/${CALICO_VERSION}/manifests/calico.yaml" \
      /opt/sim/calico.yaml \
    && grep -q '# - name: CALICO_IPV4POOL_CIDR' /opt/sim/calico.yaml \
    && sed -i \
        -e 's|^\( *\)# - name: CALICO_IPV4POOL_CIDR|\1- name: CALICO_IPV4POOL_CIDR|' \
        -e 's|^\( *\)#   value: "192.168.0.0/16"|\1  value: "10.244.0.0/16"|' \
        /opt/sim/calico.yaml \
    && grep -q '^ *- name: CALICO_IPV4POOL_CIDR' /opt/sim/calico.yaml \
    && grep -q '^ *value: "10.244.0.0/16"' /opt/sim/calico.yaml

RUN /opt/fetch/fetch.sh "https://raw.githubusercontent.com/kubernetes/ingress-nginx/${INGRESS_NGINX_VERSION}/deploy/static/provider/kind/deploy.yaml" \
      /opt/sim/ingress-nginx.yaml \
    && yq -i '(select(.kind == "Deployment" and .metadata.name == "ingress-nginx-controller") | .spec.template.spec.nodeSelector."ingress-ready") = "true"' \
        /opt/sim/ingress-nginx.yaml \
    && grep -q 'ingress-ready: "true"' /opt/sim/ingress-nginx.yaml \
    && sed -i 's|@sha256:[0-9a-f]\{64\}||g' /opt/sim/ingress-nginx.yaml \
    && ! grep -q '@sha256:' /opt/sim/ingress-nginx.yaml

# Changes to the published manifest. The kubelets of kind sign their own
# certificates, which metrics-server refuses unless told otherwise. It belongs on
# the control plane, the one node no question takes away. And it is asked if it
# is ready after 2 seconds instead of 20: until it is, every Namespace that is
# being deleted waits for it. The replica is written down, so that applying the
# file again also repairs one that somebody scaled to 0.
RUN /opt/fetch/fetch.sh "https://github.com/kubernetes-sigs/metrics-server/releases/download/${METRICS_SERVER_VERSION}/components.yaml" \
      /opt/sim/metrics-server.yaml \
    && yq -i '(select(.kind == "Deployment") | .spec.replicas) = 1 \
        | (select(.kind == "Deployment") | .spec.template.spec) |= ( \
          .containers[0].args += ["--kubelet-insecure-tls"] \
        | .containers[0].readinessProbe.initialDelaySeconds = 2 \
        | .containers[0].readinessProbe.periodSeconds = 2 \
        | .nodeSelector."kubernetes.io/hostname" = "kiac-sim-control-plane" \
        | .tolerations = [{"key": "node-role.kubernetes.io/control-plane", "operator": "Exists", "effect": "NoSchedule"}])' \
        /opt/sim/metrics-server.yaml \
    && grep -q -- '--kubelet-insecure-tls' /opt/sim/metrics-server.yaml \
    && grep -q 'kubernetes.io/hostname: kiac-sim-control-plane' /opt/sim/metrics-server.yaml \
    && grep -q "metrics-server:${METRICS_SERVER_VERSION}" /opt/sim/metrics-server.yaml

# The gateway-api addon manifests, staged at build time like Calico so a boot
# never reaches the network. Three patches, each verified so a drifted upstream
# manifest fails the build and not the exam:
#   - the GatewayClass ships as `nginx`; the bank contract names it `sim`, so
#     both the object and the controller's --gatewayclass flag are renamed
#   - the data-plane Service ships as LoadBalancer, which never provisions on
#     kind; ClusterIP is what the behavioral graders curl. externalTrafficPolicy
#     is only valid for NodePort/LoadBalancer, so it must go with it.
RUN /opt/fetch/fetch.sh "https://github.com/kubernetes-sigs/gateway-api/releases/download/${GATEWAY_API_VERSION}/standard-install.yaml" \
      /opt/sim/gateway-api-crds.yaml \
    && /opt/fetch/fetch.sh "https://raw.githubusercontent.com/nginx/nginx-gateway-fabric/v${NGF_VERSION}/deploy/crds.yaml" \
      /opt/sim/ngf-crds.yaml \
    && /opt/fetch/fetch.sh "https://raw.githubusercontent.com/nginx/nginx-gateway-fabric/v${NGF_VERSION}/deploy/default/deploy.yaml" \
      /opt/sim/ngf.yaml \
    && grep -q "nginx-gateway-fabric:${NGF_VERSION}" /opt/sim/ngf.yaml \
    && grep -q 'gatewayclasses.gateway.networking.k8s.io' /opt/sim/gateway-api-crds.yaml \
    && yq -i '(select(.kind == "GatewayClass" and .metadata.name == "nginx") | .metadata.name) = "sim"' /opt/sim/ngf.yaml \
    && sed -i 's|--gatewayclass=nginx|--gatewayclass=sim|' /opt/sim/ngf.yaml \
    && yq -i '(select(.kind == "NginxProxy") | .spec.kubernetes.service.type) = "ClusterIP"' /opt/sim/ngf.yaml \
    && yq -i 'del(select(.kind == "NginxProxy") | .spec.kubernetes.service.externalTrafficPolicy)' /opt/sim/ngf.yaml \
    && yq -r 'select(.kind == "GatewayClass") | .metadata.name' /opt/sim/ngf.yaml | grep -qx sim \
    && grep -q -- '--gatewayclass=sim' /opt/sim/ngf.yaml \
    && ! grep -q -- '--gatewayclass=nginx' /opt/sim/ngf.yaml \
    && yq -r 'select(.kind == "NginxProxy") | .spec.kubernetes.service.type' /opt/sim/ngf.yaml | grep -qx ClusterIP \
    && ! grep -q 'externalTrafficPolicy' /opt/sim/ngf.yaml

COPY preload.txt phase.sh /opt/sim/
COPY dns.py /opt/sim/dns.py
COPY shim.py /opt/sim/shim.py
COPY start.sh /start.sh
RUN sed -i 's/\r$//' /start.sh /opt/sim/phase.sh /opt/sim/preload.txt \
    && chmod +x /start.sh /opt/sim/dns.py /opt/sim/shim.py \
    && ln -sf /opt/sim/shim.py /usr/local/bin/kind \
    && ln -sf /opt/sim/shim.py /usr/local/bin/docker

ENV KUBECONFIG=/shared/kubeconfig

ENTRYPOINT ["/start.sh"]
