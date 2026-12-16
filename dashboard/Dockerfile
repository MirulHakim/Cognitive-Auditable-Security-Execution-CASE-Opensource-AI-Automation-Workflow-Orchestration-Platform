FROM node:22-alpine

WORKDIR /app

COPY package.json package-lock.json ./

# Vite 8 uses rolldown, which needs a native binary for the container platform.
# npm ci installs only what the lockfile lists. A lockfile made on Windows or
# macOS can miss the Alpine (musl) binary (npm/cli#4828), so check for it and
# install the exact matching rolldown version if it is missing.
RUN npm ci --no-audit --no-fund \
    && (node -e "require.resolve('@rolldown/binding-linux-x64-musl/package.json')" 2>/dev/null \
        || npm install --no-save --no-audit --no-fund "@rolldown/binding-linux-x64-musl@$(node -p "require('rolldown/package.json').version")")

COPY . .

EXPOSE 5174
CMD ["npm", "run", "dev", "--", "--host", "0.0.0.0"]
