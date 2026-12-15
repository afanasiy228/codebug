const navigation = document.querySelector('#nav-links');
const links = [
    ['Главное', 'index'], ['Тренировка', 'train'], ['Соревнования', 'contests'],
    ['Рейтинг', 'rating'], ['Подписка', 'donate'], ['Помощь', 'faq']
];
const menu = links.map(([title, page]) => page === 'train'
    ? '<a href="train.html" class="active">Тренировка</a>'
    : '<a href="https://codebug.online/' + page + '.html">' + title + '</a>').join('');
const drawer = navigation.querySelector('.nav-drawer');
drawer.innerHTML = navigation.querySelector('.nav-primary').innerHTML = menu;
navigation.querySelector('.nav-burger').onclick = event => {
    const open = document.body.classList.toggle('nav-open');
    event.currentTarget.setAttribute('aria-expanded', open);
    drawer.setAttribute('aria-hidden', !open);
};
