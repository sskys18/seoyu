FROM oven/bun:1.4.0 AS builder
WORKDIR /build
COPY package.json bun.lock tsconfig.json biome.json bunfig.toml ./
COPY packages ./packages
COPY scripts ./scripts
RUN bun install --frozen-lockfile --ignore-scripts && bun run build
RUN bun -e 'import {installPinnedGjc,readPinnedGjcVersion} from "./packages/cli/src/gjc-install.ts"; await installPinnedGjc({home:"/opt/seoyu",version:await readPinnedGjcVersion("dist/package.json")})'
RUN chmod -R a+rX /opt/seoyu/gjc

FROM oven/bun:1.4.0
WORKDIR /app
COPY --from=builder /build/dist/ /usr/local/bin/
COPY --from=builder /opt/seoyu/gjc/ /opt/seoyu/gjc/
RUN useradd -m -u 1001 -U seoyu && \
    install -d -m 0700 -o seoyu -g seoyu /home/seoyu/.seoyu && \
    ln -s /opt/seoyu/gjc /home/seoyu/.seoyu/gjc
USER seoyu
ENV SEOYU_HOME=/home/seoyu/.seoyu HOME=/home/seoyu
VOLUME /home/seoyu/.seoyu
HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 CMD ["seoyu", "status"]
CMD ["seoyu-gateway", "daemon"]
