FROM node:24.15.0-alpine3.23 AS build
WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci

COPY . .
RUN npm run build
# Pre-compress for nginx gzip_static. sw.js gets no .gz twin (nginx may still gzip it on the fly, which is harmless).
# `find -exec ... +` fails the build if gzip fails; the test makes sure the .gz files really exist.
RUN find dist -type f \( -name '*.js' -o -name '*.css' -o -name '*.svg' -o -name '*.html' -o -name '*.webmanifest' \) ! -name 'sw.js' -exec gzip -9 -k {} + \
  && test -f dist/index.html.gz


FROM nginx:alpine
COPY --from=build /app/dist /usr/share/nginx/html/app
COPY nginx.conf /etc/nginx/conf.d/default.conf
