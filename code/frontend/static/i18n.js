/* Global-edition UI language switcher. Source templates remain Chinese for the optional zh-CN locale. */
(function () {
  'use strict';

  var translations = {
    '绘芽 - 儿童绘本定制': 'StorySprout - Personalized Children\'s Books',
    '绘芽': 'StorySprout', '书屋': 'Home', '创作': 'Create', '社区': 'Community',
    '绘本馆': 'Library', '订单': 'Orders', '操作教程': 'How it works', '我的': 'My account',
    '反馈': 'Feedback', '你好呀，小画家': 'Hello, little creator',
    '给童年，一本会发光的故事': 'A storybook made just for childhood',
    '把宝贝的奇思妙想，变成一本真的绘本': 'Turn your child\'s imagination into a real storybook',
    '只需说说孩子的名字、爱好和一个小愿望，绘芽就会为 TA 写故事、画插图，还能印成精装书收藏。': 'Share a name, a few favorites and a wish. We\'ll write the story, illustrate it, and make it ready to treasure.',
    '变出我们的故事': 'Create our story', '服务特点': 'Highlights', '7 分钟完成设定': 'Set up in minutes',
    '孩子专属主角': 'Your child is the hero', '可印刷收藏': 'Ready to print and treasure',
    '今日魔法已就绪': 'Today\'s magic is ready', '小小冒险，只要三步': 'A little adventure in three steps',
    '一起完成第一本专属故事': 'Make your first personalized story', '不会写故事也没关系，小绘会一路陪着你。': 'No writing experience needed — we\'ll guide you all the way.',
    '选小主角': 'Choose the hero', '写下名字与爱好': 'Add a name and favorites', '上传照片会更像宝贝': 'A photo makes the character more familiar',
    '约 2 分钟': 'About 2 minutes', '说个小秘密': 'Share a little wish', '告诉小绘一个愿望': 'Tell us one special wish',
    '把回忆变成故事线索': 'Turn memories into story ideas', '约 3 分钟': 'About 3 minutes',
    '生成绘本': 'Create the book', '定制专属绘本并绘制插图': 'Personalize the story and illustrations', '完成后共读或印刷收藏': 'Read together or print a keepsake',
    '魔法生成中': 'Magic in progress', '加载中...': 'Loading...', '绘本社区': 'Story community', '查看全部 →': 'View all →',
    '把温暖的故事，种进社区': 'Plant warm stories in our community', '在这里遇见其他家庭的完整绘本，读到喜欢的故事，就送上一朵花吧。': 'Discover full storybooks from other families and send a flower to stories you love.',
    '完整公开': 'Shared in full', '友善互动': 'Kind interactions', '一起共读': 'Read together', '我的花朵': 'My flowers', '领取今日 1 朵花': 'Claim today\'s flower', '1 元购买 10 朵': 'Buy 10 flowers',
    '花朵小铺': 'Flower shop', '大家正在分享的绘本': 'Stories people are sharing', '每本作品均由创作者主动选择完整公开': 'Every story is shared in full by its creator.',
    '基本信息': 'Basic information', '孩子姓名 *': 'Child\'s name *', '年龄 *': 'Age *', '性别 *': 'Gender *', '其他（可选）': 'Other (optional)',
    '如：小明': 'e.g. Alex', '如：5岁': 'e.g. 5', '请选择': 'Please select', '男宝 👦': 'Boy 👦', '女宝 👧': 'Girl 👧',
    '如：星座、属相、小名、口头禅等': 'e.g. nickname, favorite saying, or anything special', '性格与兴趣': 'Personality & interests',
    '性格（可选）': 'Personality (optional)', '爱好（可选）': 'Interests (optional)', '喜欢的动物（可选）': 'Favorite animal (optional)',
    '如：活泼好动': 'e.g. curious and energetic', '如：画画、恐龙': 'e.g. drawing, dinosaurs', '如：小狗': 'e.g. dogs',
    '故事素材': 'Story ingredients', '最近发生的事（可选）': 'Something recent (optional)', '心情（可选）': 'Mood (optional)', '期待的事（可选）': 'Something to look forward to (optional)',
    '故事主题（可选）': 'Story theme (optional)', '家庭成员（可选）': 'Family members (optional)', '特别愿望（可选）': 'Special wish (optional)',
    '如：上周去了动物园': 'e.g. visited the zoo last week', '如：开心': 'e.g. happy', '如：过生日': 'e.g. a birthday', '如：冒险、成长': 'e.g. adventure, growing up',
    '如：爸爸、妈妈': 'e.g. Mom, Dad', '如：想当宇航员': 'e.g. become an astronaut', '上传照片（选填，最多2张）': 'Add photos (optional, up to 2)',
    '点击上传孩子照片': 'Click to upload photos', '上传后会画得更像宝贝；不上传也会根据资料自动设计卡通主角': 'Photos help make the character look familiar. Without one, we\'ll design a character from the details you share.',
    '选择绘本套餐': 'Choose your storybook', '版本选择': 'Format', '仅电子版': 'Digital only', 'PDF 下载': 'PDF download', '实物版+电子版': 'Printed + digital',
    '印刷邮寄 + PDF': 'Printed delivery + PDF', '装订方式': 'Binding', '无线精装': 'Perfect bound', '稳固耐翻': 'Made for many reads',
    '蝴蝶对裱': 'Lay-flat binding', '摊开平展': 'Opens flat', '12 页': '12 pages', '20 页': '20 pages', '32 页': '32 pages',
    '短篇精品': 'Short and sweet', '标准故事': 'Classic story', '丰富长卷': 'Extended adventure', '请选择装订': 'Choose a binding',
    '选择后显示价格': 'Price shown after selection', '实物版价格不含运费。提交纸质版绘本时可先抽取本单运费折扣。': 'Shipping is not included. You can draw for a shipping discount before ordering a printed book.',
    '提交并生成绘本': 'Create my storybook', '打开小绘智能填表助手': 'Open the story helper', '我是小绘': 'I\'m Sprout',
    '点我聊天，我会帮你整理孩子信息并自动填表。': 'Chat with me and I\'ll organize your details and fill in the form.',
    '请填写孩子姓名、年龄并选择性别': 'Please enter the child\'s name and age, then select a gender.', '请选择绘本套餐': 'Please choose a storybook package',
    '请选择装订方式': 'Please choose a binding type', '正在审核并创建支付订单...': 'Reviewing details and creating your order...', '生成失败': 'Could not create the book',
    '网络错误': 'Network error', '再创作一本': 'Create another book', '电子版': 'Digital edition', '实物版': 'Printed edition',
    '退出登录': 'Sign out', '登录': 'Sign in', '注册': 'Create account', '忘记密码': 'Forgot password?', '保存': 'Save', '取消': 'Cancel', '关闭': 'Close'
  };

  var textOriginal = new WeakMap();
  var attrOriginal = new WeakMap();
  var locale = localStorage.getItem('kidbook_locale') || 'en';

  function translated(value) { return translations[value] || value; }
  function updateText(node) {
    if (!node.nodeValue || !node.nodeValue.trim()) return;
    if (!textOriginal.has(node)) textOriginal.set(node, node.nodeValue);
    var original = textOriginal.get(node);
    var nextValue = locale === 'en' ? translated(original) : original;
    if (node.nodeValue !== nextValue) node.nodeValue = nextValue;
  }
  function updateAttributes(element) {
    ['placeholder', 'title', 'aria-label', 'alt'].forEach(function (name) {
      var value = element.getAttribute(name);
      if (!value) return;
      var saved = attrOriginal.get(element) || {};
      if (!(name in saved)) { saved[name] = value; attrOriginal.set(element, saved); }
      var nextValue = locale === 'en' ? translated(saved[name]) : saved[name];
      if (element.getAttribute(name) !== nextValue) element.setAttribute(name, nextValue);
    });
  }
  function translateTree(root) {
    if (!root) return;
    if (root.nodeType === Node.TEXT_NODE) { updateText(root); return; }
    if (root.nodeType !== Node.ELEMENT_NODE && root.nodeType !== Node.DOCUMENT_NODE) return;
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    var node;
    while ((node = walker.nextNode())) updateText(node);
    if (root.querySelectorAll) root.querySelectorAll('*').forEach(updateAttributes);
    if (root.nodeType === Node.ELEMENT_NODE) updateAttributes(root);
  }
  function applyLocale() {
    document.documentElement.lang = locale;
    translateTree(document.body);
    var selector = document.getElementById('localeSelector');
    if (selector) selector.value = locale;
  }
  function setLocale(nextLocale) {
    locale = nextLocale === 'zh-CN' ? 'zh-CN' : 'en';
    localStorage.setItem('kidbook_locale', locale);
    applyLocale();
  }
  window.KidBookI18n = { setLocale: setLocale, getLocale: function () { return locale; } };
  document.addEventListener('DOMContentLoaded', function () {
    applyLocale();
    new MutationObserver(function (records) {
      if (locale !== 'en') return;
      records.forEach(function (record) {
        record.addedNodes.forEach(translateTree);
        if (record.type === 'characterData') updateText(record.target);
      });
    }).observe(document.body, { childList: true, subtree: true, characterData: true });
  });
}());
