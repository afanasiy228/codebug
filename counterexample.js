(() => {
const labels = {
    MATCH: 'Ответы совпали',
    WA: 'Контрпример найден',
    TL: 'Превышено время — зачёт',
    INVALID_INPUT: 'Некорректный ввод',
    GENERATOR_ERROR: 'Ошибка генератора C++17',
    JUDGE_ERROR: 'Ошибка проверки'
};

async function requestCounter(path, body = null, isPublic = false) {
    const headers = {};
    const token = getUser() ? await getFreshAuthToken({ timeoutMs: 5000 }) : null;
    if (token) headers.Authorization = 'Bearer ' + token;
    if (!token && !isPublic) {
        statusText.textContent = 'Войдите в аккаунт для проверки.';
        return null;
    }
    const options = {headers, cache: 'no-store'};
    if (body) {
        headers['Content-Type'] = 'application/json';
        options.method = 'POST';
        options.body = JSON.stringify(body);
    }
    const response = await fetch(getTasksApiBase() + '/counterexamples' + path, options);
    const result = await response.json();
    if (response.status === 429 && result.wait) {
        nextSubmission = Date.now() + result.wait * 1000;
        return result;
    }
    if (!response.ok) throw new Error(result.error || 'HTTP ' + response.status);
    return result;
}

        let vSplit = document.getElementById("vSplit");
        let left = document.getElementById("leftPanel");
        let isV = false;

        vSplit.addEventListener("mousedown", () => isV = true);
        document.addEventListener("mouseup", () => {
            isV = false;
            isH = false;
        });

        document.addEventListener("mousemove", e => {

            if (isV) {
                let w = e.clientX;
                if (w < 200) w = 200;
                if (w > window.innerWidth * 0.7) w = window.innerWidth * 0.7;
                left.style.width = w + "px";
            }

            if (isH) {
                let newHeight = window.innerHeight - e.clientY - 70;
                if (newHeight < 120) newHeight = 120;
                if (newHeight > window.innerHeight * 0.7) newHeight = window.innerHeight * 0.7;
                testsPanel.style.height = newHeight + "px";
            }

        });
        let isH = false;
        const hSplit = document.getElementById("hSplit");
        const testsPanel = document.getElementById("testsPanel");
        hSplit.onmousedown = () => isH = true;

const byId = id => document.getElementById(id);
const taskId = new URLSearchParams(location.search).get('id');
const submitButton = byId('submit');
const runButton = byId('run');
const input = byId('customInput');
const generator = byId('source');
const statusText = byId('status');
let isGenerator = false;
let sending = false;
let running = false;
let nextSubmission = 0;
const draftKey = 'countertest:' + getUser() + ':' + taskId;

function highlight(code) {
    const pattern = /#include|<\w+>|"[^"]*"|'[^']*'|\b(?:int|long|auto|using|namespace|vector|map|struct|bool|constexpr|double|static_cast|if|else|for|return|while|break|false|true|\d+)\b/g;
    for (const [i, line] of code.split('\n').entries()) {
        const row = document.createElement('span');
        row.dataset.line = i + 1;
        let start = 0;
        for (const match of line.matchAll(pattern)) {
            row.append(line.slice(start, match.index));
            const token = match[0];
            let tag = 'i';
            if (/^(if|else|for|return|while|break)$/.test(token)) tag = 'b';
            if (/^["']/.test(token) || (token.startsWith('<') && line.startsWith('#'))) tag = 'em';
            if (/^\d/.test(token)) tag = 'strong';
            const element = document.createElement(tag);
            element.textContent = token;
            row.append(element);
            start = match.index + token.length;
        }
        row.append(line.slice(start) || (line ? '' : ' '));
        byId('editor').append(row);
    }
}

function template(task) {
    const body = task.generatorTemplate === "million"
        ? "    int n = 1'000'000;\n    cout << n + 1 << '\\n';\n    for (int i = 0; i < n; ++i) {\n        cout << 0 << ' ';\n    }\n    cout << 1 << '\\n';"
        : task.example.split('\n').map(line => '    cout << "' + line + '" << \'\\n\';').join('\n');
    return '#include <iostream>\nusing namespace std;\n\nint main() {\n' + body + '\n    return 0;\n}';
}

function selectMode(useGenerator) {
    isGenerator = useGenerator;
    byId('manual').hidden = byId('sample').hidden = runButton.hidden = isGenerator;
    byId('generator').hidden = !isGenerator;
    for (const id of ['manualTab', 'generatorTab']) {
        const active = (id === 'generatorTab') === isGenerator;
        byId(id).classList.toggle('active', active);
        byId(id).setAttribute('aria-pressed', active);
    }
    byId('testsPanel').scrollTop = 0;
    statusText.textContent = '';
    updateButtons();
}

function updateButtons() {
    const seconds = Math.max(0, Math.ceil((nextSubmission - Date.now()) / 1000));
    submitButton.disabled = seconds > 0 || sending;
    submitButton.textContent = sending ? 'Проверяем…' : seconds ? 'Отправить · ' + seconds + ' с' : 'Отправить';
    runButton.disabled = running;
    runButton.textContent = running ? 'Запускаем…' : 'Запустить код';
}

async function refreshState() {
    const state = await requestCounter('/state');
    if (!state) return;
    nextSubmission = Date.now() + state.wait * 1000;
    const history = state.history.filter(record => String(record.id) === taskId);
    const table = byId('subs');
    table.replaceChildren();
    if (!history.length) {
        const cell = table.insertRow().insertCell();
        cell.colSpan = 4;
        cell.textContent = 'Пока нет посылок';
    }
    history.forEach((record, i) => {
        const row = table.insertRow();
        for (const value of [history.length - i, record.mode, labels[record.verdict], new Date(record.timestamp).toLocaleTimeString("ru-RU")]) {
            row.insertCell().textContent = value;
        }
        if (record.accepted) row.cells[2].className = 'accepted';
    });
    updateButtons();
}

async function perform(submit) {
    const useCode = submit && isGenerator;
    const value = useCode ? generator.value : input.value;
    statusText.classList.remove('success');
    if (!value.trim()) {
        statusText.textContent = useCode ? 'Введите код генератора.' : 'Введите тест.';
        return;
    }
    if (submit) sending = true;
    else {
        running = true;
        byId('customOutput').textContent = 'Компиляция C++17…';
    }
    statusText.textContent = '';
    updateButtons();
    try {
        const payload = useCode ? {generator: value, language: 'cpp'} : {input: value};
        const result = await requestCounter('/' + taskId + (submit ? '/submit' : '/run'), payload);
        if (!result) {
            byId('customOutput').textContent = '';
            return;
        }
        if (submit) {
            statusText.classList.toggle('success', !!result.accepted);
            statusText.textContent = labels[result.verdict] || result.message;
        } else {
            byId('customOutput').textContent = result.message;
        }
    } catch {
        statusText.textContent = 'Не удалось получить ответ сервера.';
        if (!submit) byId('customOutput').textContent = '';
    } finally {
        if (submit) {
            await refreshState().catch(() => {});
            sending = false;
        } else running = false;
        updateButtons();
    }
}

async function loadAdminReview(task) {
    if (!await checkAdminAccess()) return;
    const review = await requestCounter('/' + taskId + '/admin-review');
    if (!review) return;
    byId('reviewLimits').textContent = `Лимит времени — ${task.limits.timeMs} мс, размер ввода — ${task.limits.inputBytes} байт`;
    byId('reviewSolution').textContent = review.solution;
    byId('reviewValidator').textContent = review.validator;
    byId('reviewTests').textContent = review.witnesses.join('\n\n') || 'Нет контрольных тестов';
    byId('adminReview').hidden = false;
}

async function init() {
    submitButton.disabled = true;
    updateNavbar();
    const nav = document.querySelectorAll('#nav-links a[href="train.html"]');
    nav.forEach(link => link.href = "train.html#counterexamples");
    if (!/^\d+$/.test(taskId)) return location.replace('train.html#counterexamples');
    const task = await requestCounter('/' + taskId, null, true);
    document.title = task.title + ' — CodeBug';
    byId('taskTitle').textContent = task.title;
    const sections = task.statement.split(/^## .+$/m);
    byId('statement').textContent = sections[0].trim().replaceAll('**', '');
    byId('limits').textContent = sections[1]?.trim() || '';
    byId('output').textContent = sections[2]?.trim() || '';
    const sample = document.querySelector('.testcase-block');
    byId('examples').replaceChildren();
    for (const example of task.examples) {
        const block = sample.cloneNode(true);
        const fields = block.querySelectorAll('pre');
        fields[0].textContent = example.input.trimEnd();
        fields[1].textContent = example.output.trimEnd();
        fields.forEach(field => field.removeAttribute('id'));
        byId('examples').append(block);
    }
    loadAdminReview(task).catch(console.warn);
    task.example = task.examples[0]?.input.trimEnd() || '';
    highlight(task.code);
    input.value = sessionStorage.getItem(draftKey) || '';
    generator.value = sessionStorage.getItem(draftKey + ':cpp') ?? template(task);
    generator.oninput = () => sessionStorage.setItem(draftKey + ':cpp', generator.value);
    input.oninput = () => {
        byId('customOutput').textContent = '';
        sessionStorage.setItem(draftKey, input.value);
    };
    byId('manualTab').onclick = () => selectMode(false);
    byId('generatorTab').onclick = () => selectMode(true);
    byId('sample').onclick = () => {
        input.value = task.example;
        input.oninput();
        input.focus();
    };
    for (const copy of document.querySelectorAll('.kf-copy')) {
        copy.onclick = async () => {
            await navigator.clipboard.writeText(copy.nextElementSibling.textContent);
            copy.textContent = 'Скопировано';
            setTimeout(() => copy.textContent = 'Скопировать', 1100);
        };
    }
    if (getUser()) await refreshState().catch(console.warn);
    updateButtons();
    runButton.onclick = () => perform(false);
    submitButton.onclick = () => perform(true);
    window.addEventListener('focus', () => { if (getUser()) refreshState().catch(console.warn); });
    setInterval(updateButtons, 250);
}
init().catch(error => {
    byId('taskTitle').textContent = 'Задача недоступна';
    statusText.textContent = 'Обновите страницу или вернитесь к тренировке.';
    console.warn(error);
});
})();
