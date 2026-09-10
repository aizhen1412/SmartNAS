// Build-time only. Checked-in output makes NAS deployment independent of Node/CDNs.
import {mkdirSync, copyFileSync, cpSync} from 'node:fs';
import {execFileSync} from 'node:child_process';
execFileSync('npm', ['run', 'build:css'], {stdio: 'inherit'});
const base = 'web/vendor/fontawesome';
mkdirSync(base, {recursive: true});
mkdirSync(`${base}/css`, {recursive: true});
copyFileSync('node_modules/@fortawesome/fontawesome-free/css/all.min.css', `${base}/css/all.min.css`);
cpSync('node_modules/@fortawesome/fontawesome-free/webfonts', `${base}/webfonts`, {recursive: true});
copyFileSync('node_modules/@fortawesome/fontawesome-free/LICENSE.txt', `${base}/LICENSE.txt`);
copyFileSync('node_modules/tailwindcss/LICENSE', 'web/vendor/tailwind-LICENSE');
