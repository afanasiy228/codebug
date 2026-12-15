const byId = id => document.getElementById(id);
const taskId = new URLSearchParams(location.search).get('id') || 'first';
const submitButton = byId('submit');
const runButton = byId('run');
const input = byId('customInput');
const generator = byId('source');
const statusText = byId('status');
let isGenerator = false;
let sending = false;
let running = false;
let nextSubmission = 0;
const draftKey = 'countertest:' + taskId;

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
    const body = task.id === 'first'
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
    const state = await fetch('/state', {cache:'no-store'}).then(response => response.json());
    nextSubmission = Date.now() + state.wait * 1000;
    const history = state.history.filter(record => record.id === taskId);
    const table = byId('subs');
    table.replaceChildren();
    if (!history.length) {
        const cell = table.insertRow().insertCell();
        cell.colSpan = 4;
        cell.textContent = 'Пока нет посылок';
    }
    history.forEach((record, i) => {
        const row = table.insertRow();
        for (const value of [history.length - i, record.mode, record.message, record.time]) {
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
        const response = await fetch('/' + (submit ? 'submit' : 'run') + '/' + taskId, {
            method:'POST', headers:{'Content-Type':'application/json'},
            body: JSON.stringify(useCode ? {generator:value} : {input:value})
        });
        const result = await response.json();
        if (submit) {
            statusText.classList.toggle('success', !!result.accepted);
            statusText.textContent = result.message;
            if (result.accepted) {
                statusText.textContent += '. Код выдал ' + result.actual + ', ожидалось ' + result.expected;
            }
        } else {
            byId('customOutput').textContent = result.message;
        }
    } catch {
        statusText.textContent = 'Не удалось получить ответ от локального сервера.';
        if (!submit) byId('customOutput').textContent = '';
    } finally {
        if (submit) {
            await refreshState().catch(() => {});
            sending = false;
        } else running = false;
        updateButtons();
    }
}

async function init() {
    submitButton.disabled = true;
    const {tasks} = await fetch('/catalog').then(response => response.json());
    const task = tasks.find(item => item.id === taskId);
    if (!task) return location.replace('train.html');
    document.title = task.title + ' — CodeBug';
    byId('taskTitle').textContent = task.title;
    for (const key of ['statement','limits','output','example','answer']) byId(key).textContent = task[key];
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
    await refreshState();
    runButton.onclick = () => perform(false);
    submitButton.onclick = () => perform(true);
    window.addEventListener('focus', refreshState);
    setInterval(updateButtons, 250);
}
init();
