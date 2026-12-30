"""Data masking of what people really type: names, numbers and addresses in ordinary sentences, in several languages.

All people, numbers and passwords here are invented.
"""

from __future__ import annotations

import asyncio
import json
import random
import time

import pytest

from swarm.security import masking

HIDE = [        # (what somebody types, what must not reach the model)
    ('my name is  karim  haddad and id 818272636 check the  staus online', ['karim', 'haddad', '818272636']),
    ('my name is karim haddad', ['karim', 'haddad']),
    ('My name is Karim.', ['Karim']),
    ("my name's karim haddad, nice to meet you", ['karim', 'haddad']),
    ('MY NAME IS KARIM HADDAD', ['KARIM', 'HADDAD']),
    ('hi i am karim haddad from beirut', ['karim', 'haddad']),
    ("I'm Karim Haddad", ['Karim', 'Haddad']),
    ('im karim haddad', ['karim', 'haddad']),
    ('Hello, I am Karim', ['Karim']),
    ('call me karim', ['karim']),
    ('you can call me Karim please', ['Karim']),
    ('this is Karim Haddad speaking', ['Karim', 'Haddad']),
    ("my wife's name is leila khoury and she is 34", ['leila', 'khoury']),
    ('her name is Leila', ['Leila']),
    ('the customer is named Omar El Hajj', ['Omar', 'Hajj']),
    ('a patient called Sara Nassar came', ['Sara', 'Nassar']),
    ('name karim haddad phone 70123456', ['karim', 'haddad', '70123456']),
    ('name: karim haddad', ['karim', 'haddad']),
    ('Patient: Zyphora Quillon\nAddress: 2 Harbour Lane, Leeds LS1 4AP', ['Zyphora', 'Quillon', 'Harbour']),
    ('Customer: Zyphora Quillon\nBorn: 02.03.1984', ['Zyphora', 'Quillon', '02.03.1984']),
    ('Address: 2 Harbour Lane, Leeds LS1 4AP\nName: zyphora quillon', ['zyphora', 'quillon']),
    ('Name - Karim Haddad', ['Karim', 'Haddad']),
    ('full name is karim haddad', ['karim', 'haddad']),
    ('send an email to Leila Khoury about the invoice', ['Leila', 'Khoury']),
    ('send email to leila khoury', ['leila', 'khoury']),
    ('Please ask John Smith to review', ['John', 'Smith']),
    ('Dear Mr. Haddad, thanks', ['Haddad']),
    ('Dr. Sara Nassar signed it', ['Sara', 'Nassar']),
    ('regards,\nKarim Haddad', ['Karim', 'Haddad']),
    ('my boss Mohammad Ali Fakhoury wants it', ['Mohammad', 'Fakhoury']),
    ("O'Brien is his surname, Patrick O'Brien", ["Patrick O'Brien"]),
    ('my name is José Núñez-García', ['José', 'Núñez', 'García']),
    ('my name is Anne-Marie Dupont', ['Anne-Marie', 'Dupont']),
    ('my id is 818272636', ['818272636']),
    ('ID: 818272636', ['818272636']),
    ('id number 343-433-443', ['343-433-443']),
    ('my national id is 000123456789', ['000123456789']),
    ('passport RL1234567', ['RL1234567']),
    ('my passport number is LR 1234567', ['1234567']),
    ('customer id 99887766 did not pay', ['99887766']),
    ('student id: 202312345', ['202312345']),
    ('account number 0012345678', ['0012345678']),
    ('my account is 0012345678', ['0012345678']),
    ('ssn 123-45-6789', ['123-45-6789']),
    ('my ssn is 123456789', ['123456789']),
    ('employee #445566', ['445566']),
    ('my phone is 70123456', ['70123456']),
    ('my phone number is 70 123 456', ['70 123 456']),
    ('call me on 71/123456', ['71/123456']),
    ('my number is 03123456', ['03123456']),
    ('whatsapp me 76-123456', ['76-123456']),
    ('mobile 961 70 123 456', ['70 123 456']),
    ('+96170123456', ['70123456']),
    ('tel. 01/234567', ['234567']),
    ('reach me at (555) 123-4567', ['123-4567']),
    ('+1 (555) 123-4567', ['123-4567']),
    ('+44 20 7946 0958', ['7946']),
    ('0044 20 7946 0958', ['7946']),
    ('555.123.4567', ['123.4567']),
    ('i live at 12 Hamra Street, Beirut', ['12 Hamra']),
    ('my address is 45 rue Monot, Achrafieh, Beirut', ['45 rue', 'Monot']),
    ('we live in 221B Baker Street', ['221B', 'Baker']),
    ('ship it to 1600 Pennsylvania Avenue NW, Washington, DC 20500', ['1600 Penn']),
    ('i was born on 12/03/1990', ['12/03/1990']),
    ('born 12 March 1990', ['12 March 1990']),
    ('my birthday is March 12, 1990', ['March 12, 1990']),
    ('dob 1990-03-12', ['1990-03-12']),
    ('my date of birth is 12.3.1990', ['12.3.1990']),
    ('my password is Hunter2!x', ['Hunter2!x']),
    ('password: Hunter2!x', ['Hunter2!x']),
    ('the pin is 4821', ['4821']),
    ('pass = s3cretpw', ['s3cretpw']),
    ('the api key is abcd1234efgh5678ijkl', ['abcd1234efgh']),
    ('username karim90 password qwerty99', ['qwerty99']),
    ('login with user karim and password qwerty99', ['qwerty99']),
    ('mail karim@example.com', ['karim@']),
    ('KARIM.HADDAD@EXAMPLE.CO.UK', ['KARIM']),
    ('karim (at) example (dot) com', ['karim']),
    ('karim at example dot com', ['karim']),
    ('karim@example.com,leila@example.com;omar@example.com', ['karim@', 'leila@', 'omar@']),
    ('<karim@example.com>', ['karim@']),
    ('mailto:karim@example.com', ['karim@']),
    ('karim+tag@example.com.', ['karim']),
    ('https://x.example/?email=karim%40example.com', ['karim%40']),
    ('كريم@مثال.السعودية', ['كريم']),
    ('card 4111 1111 1111 1111 exp 12/27 cvv 123', ['4111 1111']),
    ('4111111111111111', ['4111111111']),
    ('4111-1111-1111-1111', ['4111-1111']),
    ('iban LB62 0999 0000 0001 0019 0122 9114', ['0999 0000']),
    ('LB62099900000001001901229114', ['0999000']),
    ('de89370400440532013000', ['370400440532']),
    ('اسمي كريم حداد', ['كريم', 'حداد']),
    ('أنا اسمي كريم حداد ورقم هويتي 818272636', ['كريم', 'حداد', '818272636']),
    ('انا كريم حداد', ['كريم', 'حداد']),
    ('رقم هاتفي 70123456', ['70123456']),
    ('رقمي ٧٠١٢٣٤٥٦', ['٧٠١٢٣٤٥٦']),
    ('رقم الهوية: ٣٤٣٤٣٣٤٤٣', ['٣٤٣٤٣٣٤٤٣']),
    ('عنواني شارع الحمرا ١٢ بيروت', ['الحمرا']),
    ('تاريخ ميلادي 12/03/1990', ['12/03/1990']),
    ('كلمة السر هي Hunter2!x', ['Hunter2!x']),
    ('الاسم: كريم حداد', ['كريم', 'حداد']),
    ('اسم الزبون ليلى خوري', ['ليلى', 'خوري']),
    ('+٩٦١٧٠١٢٣٤٥٦', ['٧٠١٢٣٤٥٦']),
    ("je m'appelle Karim Haddad", ['Karim', 'Haddad']),
    ('mon nom est karim haddad', ['karim', 'haddad']),
    ('mon numéro est le 70 12 34 56', ['70 12 34 56']),
    ('mon numéro de téléphone est 06 12 34 56 78', ['12 34 56']),
    ("j'habite au 12 rue de la Paix, Paris", ['12 rue']),
    ('ismi karim haddad', ['karim', 'haddad']),
    ('my name\xa0is\u200b karim haddad', ['karim', 'haddad']),
    ('my name is **Karim Haddad**', ['Karim', 'Haddad']),
    ('my name is "karim haddad"', ['karim', 'haddad']),
    ('my name is\nkarim haddad', ['karim', 'haddad']),
    ('m\u200by name is karim, id 343\u200b433443', ['433443']),
    ('i am karim haddad my id 818272636 my phone 70123456 my mail karim@example.com', ['karim', 'haddad', '818272636', '70123456']),
    ('my name is karim haddad. Karim likes tea. tell KARIM HADDAD', ['karim', 'Karim', 'KARIM', 'haddad', 'HADDAD']),
    ('name,id,phone\nkarim haddad,818272636,70123456', ['karim', 'haddad', '818272636', '70123456']),
    ('Name;Phone\nKarim Haddad;70123456', ['Karim', '70123456']),
    ('{"name":"karim haddad","id":818272636,"phone":"70123456"}', ['karim', '818272636', '70123456']),
    ('الاسم,الهاتف\nكريم حداد,70123456', ['كريم', '70123456']),
    ('first_name,last_name,email\nkarim,haddad,k@example.com', ['karim', 'haddad', 'k@']),
    ('<name>Karim Haddad</name><phone>70123456</phone>', ['Karim', '70123456']),
    ('name: Karim Haddad\nemail: k@example.com', ['Karim', 'k@']),
    ("INSERT INTO customers (name, phone) VALUES ('Karim Haddad', '70123456'), ('Leila Khoury', '71123456');", ['Karim', '70123456', 'Leila', '71123456']),
    ('hey my name is zeynep fakih i need help with python', ['zeynep', 'fakih']),
    ('my name is tarek and i want to build a website', ['tarek']),
    ("i'm hussein, 24 years old, from tripoli", ['hussein']),
    ('Hi, Rania here', ['Rania']),
    ('its nour again', ['nour']),
    ('my name is ali and my friend name is hadi shuman', ['ali', 'hadi', 'shuman']),
    ('my friends are Omar Aziz and Lina Haddad', ['Omar', 'Lina', 'Haddad']),
    ('the invoice is for mr khalil daher', ['khalil', 'daher']),
    ('write a cv for hassan mroueh born in 1999', ['hassan', 'mroueh']),
    ('make a letter from Jean-Pierre Abou Khalil to the bank', ['Jean-Pierre', 'Khalil']),
    ('My Name Is Rami Saleh', ['Rami', 'Saleh']),
    ('name=karim haddad; phone=70123456; id=818272636', ['karim', '70123456', '818272636']),
    ('Name : Rami Saleh , ID : 000099887766', ['Rami', 'Saleh', '000099887766']),
    ('my id card number is 818272636', ['818272636']),
    ('ID No. 818272636', ['818272636']),
    ('id is 818272636', ['818272636']),
    ('the id of karim is 818272636', ['818272636', 'karim']),
    ('my ID=818272636.', ['818272636']),
    ('id:818272636,name:karim haddad', ['818272636']),
    ('here is my id 818272636 and my wife id 818272634', ['818272636', '818272634']),
    ('identity number: 199012345678', ['199012345678']),
    ('my civil id 12345678901', ['12345678901']),
    ('employee id E12345', ['E12345']),
    ('patient no 5567788', ['5567788']),
    ('my phone:70123456', ['70123456']),
    ('phone 70-123-456', ['70-123-456']),
    ('tel:+961 1 234 567', ['234 567']),
    ('my whatsapp number is +961-70-123456', ['70-123456']),
    ('you can reach me on 70 12 34 56', ['12 34 56']),
    ('her mobile is 0791234567', ['0791234567']),
    ('(961) 70 123456', ['70 123456']),
    ('phone number 00961 70 123 456', ['123 456']),
    ('call Lina at 03 456 789', ['Lina', '456 789']),
    ('I live in Hamra street building 12 floor 3', ['Hamra']),
    ('home address: Verdun, Rachid Karami street, bldg 40', ['Karami']),
    ('my adress is 12 Main St, Springfield', ['12 Main']),
    ('send the package to 742 Evergreen Terrace, Springfield', ['742 Evergreen']),
    ('birthday: 5 May 1988', ['5 May 1988']),
    ('DOB: 05/05/1988', ['05/05/1988']),
    ('I was born in March 12 1990', ['March 12 1990']),
    ('my dad was born 1/2/1950', ['1/2/1950']),
    ('wifi password: MyHome2024', ['MyHome2024']),
    ('pwd qwe123!!', ['qwe123!!']),
    ('my password is sunflowerfield', ['sunflowerfield']),
    ('PIN: 9931', ['9931']),
    ('otp 559213', ['559213']),
    ('token: ghp_abcdefghijklmnopqrstuvwxyz0123456789', ['ghp_abc']),
    ('my gmail pass is Karim@1990', ['Karim@1990']),
    ('my email is karim.haddad99@example.com and backup k_h@example.org', ['karim.haddad99', 'k_h@']),
    ('email: karim . haddad @ example.com', ['haddad @']),
    ('أنا اسمي سارة', ['سارة']),
    ('إسمي علي عبّاس', ['علي', 'عبّاس']),
    ('اسم زوجتي منى خليل', ['منى', 'خليل']),
    ('هاتفي هو ٧٠-١٢٣٤٥٦', ['١٢٣٤٥٦']),
    ('ايميلي karim@example.com ورقمي 70123456', ['karim@', '70123456']),
    ('مرحبا انا زينب', ['زينب']),
    ('عندي موعد مع الدكتور حسام نصر', ['حسام']),
    ('رقم هويته 818272636', ['818272636']),
    ('ana ismi hadi w ra2mi 70123456', ['hadi', '70123456']),
    ('bonjour, je suis Hélène Rousseau', ['Hélène', 'Rousseau']),
    ('mon numéro: 01 42 68 53 00', ['42 68']),
    ('me llamo Lucía Fernández', ['Lucía']),
    ('ich heiße Jürgen Müller', ['Jürgen', 'Müller']),
    ('Customer | Phone | Balance\n--- | --- | ---\nkarim haddad | 70123456 | 5', ['karim', '70123456']),
    ('id\tname\temail\n1001234\tomar aziz\to@example.com', ['1001234', 'omar', 'o@']),
    ('Patient,DOB\n"haddad, karim",12/03/1990', ['karim', '12/03/1990']),
    ("[{'name': 'karim haddad', 'phone': '70123456'}, {'name': 'zeynep kara', 'phone': '71123456'}]", ['karim', 'zeynep', '70123456']),
    ('user:\n  name: zeynep kara\n  phone: 70123456', ['zeynep', '70123456']),
    ('please check status for zeinab hammoud id 1122334455', ['zeinab', 'hammoud', '1122334455']),
    ('im looking for a gift for my wife Salma', ['Salma']),
    ('Mohamad Ali and Hassan are coming', ['Mohamad']),
    ('tell ali hamdan that ali must pay', ['ali']),
    ('ALI HAMDAN', ['ALI']),
    ('Hamdan, Ali', ['Hamdan', 'Ali']),
    ('سارة خوري رقمي ٧٠١٢٣٤٥٦', ['سارة', 'خوري', '٧٠١٢٣٤٥٦']),
    ('ارسل الملف الى زينب المولى غدا', ['زينب', 'المولى']),
]

KEEP = [        # nothing here is about a person
    'my name is important to me',
    'i am working on the login page',
    "I'm not sure what this does",
    'i am very tired, fix it please',
    'call me when it is done',
    'this is Python code',
    'This is React Native',
    'I am using Windows 11 Pro',
    "I'm Getting an Error",
    'the function name is parse_config',
    'the file name is report.csv',
    'the variable name is userName',
    'table name is orders',
    'its name is main',
    'the project name is swax',
    'my name is not found in the list',
    'id = 5',
    'order id 12',
    'the id is a uuid',
    'user_id: int',
    'commit id 179defd',
    'task id b2yd2lfp6',
    'process id 11716 is stuck',
    'pid 115248',
    'port 8080',
    'in 2026 we shipped 12345678 rows',
    'size: 754558826 bytes',
    'took 1798236016.75 seconds',
    'timestamp 1798236016',
    'version 2.0.4',
    '192.168.100.200',
    'issue #4473',
    'line 1234567 of the log',
    'send an email to the customer about the invoice',
    'send it to Visual Studio Code',
    'ask Claude Code to do it',
    'Hello World',
    'Visit New York and San Francisco',
    'Merry Christmas everyone',
    'United States',
    'Microsoft Office Word',
    'the password field is empty',
    'password is required',
    'password: string',
    'reset my password please',
    'the api key is missing',
    'pin the version',
    'the address is wrong',
    'address: 0x7fff5fbff8c0',
    'i live in Beirut',
    'I was born ready',
    'mark the test as done and will check later',
    'grace period is over, may be long',
    'we hope it will bill the customer',
    "def main(name: str, phone: str = '') -> None:",
    'const name = user.name;',
    'SELECT name, phone FROM customers WHERE id = 5',
    'name: build\non: push\njobs:\n  test:\n    name: Run tests',
    '{"name": "swax", "version": "0.1.10", "main": "index.js"}',
    'name = "swax"\nversion = "0.1.0"',
    'class Name(BaseModel): ...',
    'أنا أعمل على الموقع',
    'انا تعبان جدا',
    'اسمي غير موجود',
    'ما هو رقم الإصدار؟',
    'je suis fatigué',
    'the number is 42',
    'my number is 7',
    'the account is locked',
    'this is Great News',
    'Dear Customer, thanks',
    "print('my name is', name)",
    'f"my name is {name}"',
    'commit 179defd by ote',
    'E:/YT-AVB/SWARM-OF-AGENT/swarm/cli/acp.py:633',
    'a UUID like 123e4567-e89b-12d3-a456-426614174000',
    'i am a fan of coding',
    'im looking for a bug in the parser',
    "i'm done",
    'I am the owner of this repo',
    'i am running the tests on linux',
    'I am Lebanese',
    "I'm a Python Developer",
    'call me maybe',
    'call the function foo',
    'call parse_args first',
    'ask the model to answer',
    'to be or not to be',
    'from collections import Counter',
    "import sam from 'sam'",
    'for i in range(10):',
    'with open(path) as f:',
    'git push origin main',
    "git commit -m 'fix login'",
    'npm install react',
    'thank you very much',
    'thanks for the help',
    'Thanks,\nThe Team',
    'Best Regards',
    'check the id field in the table',
    'where id = 1234567',
    'the build id 20261225 failed',
    'order number 1234567',
    'invoice 2026-0001',
    'password must have 8 characters',
    'password_hash = hash(password)',
    'the token expired after 3600 seconds',
    'max tokens 100000',
    'token count: 12345678',
    'pin 13 is an output pin',
    'PIN mode',
    'the phone field accepts 10 digits',
    'phone: string',
    'call at 10:30',
    'at line 1200 of file',
    'text 12px bold',
    'address 127.0.0.1',
    'email me the results',
    'address the issue in 3 steps now',
    '10 Downing files changed',
    '12 files changed, 34 insertions',
    '3 lane road test',
    'live at http://localhost:3000',
    'the site is live at 8080 now',
    '2 way binding works',
    'born to code',
    'my name was wrong in the output',
    'name is required',
    'The name is not unique',
    'user name is empty',
    'first name is missing',
    'last name field',
    'my name should not be shown',
    'what is my name',
    'This is legacy code',
    'Visual Basic and Power BI',
    'Machine Learning Engineer',
    'Google Cloud Run',
    'Amazon Web Services',
    'Red Hat Enterprise Linux',
    'Stack Overflow',
    'New Relic',
    'the Linux Foundation',
    'Apache License, Version 2.0',
    'MIT License',
    'Los Angeles',
    'South Africa',
    'Good Morning',
    'Happy New Year',
    'class UserName:',
    'std::string name;',
    "let name = 'test'",
    'SELECT id FROM t',
    'rgb(255, 255, 255)',
    '#445566',
    '0x1234567',
    '1.2.3.4.5',
    'v2026.12.25',
    'sha256:9759d217388a01b3a4c7c15533201067b48ae819c4daafc8624e64b9409dc02d',
    'de89ab12cd34ef56ab78cd90ef12ab34',
    'انا مهندس',
    'انا اريد مساعدة',
    'رقم الصفحة 12',
    'اسم الملف تقرير',
    'كلمة السر مطلوبة',
    'العنوان غير صحيح',
    'mon code est cassé',
    'je suis développeur',
    'def info(self, fullname):\n    path = _path(self, fullname)\n    for suffix, isbytecode, ispackage in x:', 'token = self._fp.read(16)', 'address: A string or integer, either IPv4 or IPv6',
    'i am totally lost', 'im kinda new here', 'i am gonna refactor it', 'i am stuck again', 'i am super happy', 'i am back', 'i am on windows, help', 'im fixing pytest, wait',
    'صباح الخير', 'علي ان اعمل اليوم', 'امل ان تساعدني', 'هذا جميل جدا', 'حسن جدا',
]


@pytest.fixture(autouse=True)
def off():
    masking.configure(True)
    yield
    masking.configure(False)


def test_personal_data_in_sentences_never_reaches_the_model():
    leaks = []
    for text, secret in HIDE:
        mask = masking.Mask()
        masked = mask.try_text(text)
        leaks += [(text, masked, s) for s in secret if s in masked]
        assert mask.restore(masked) == text
    assert not leaks


def test_ordinary_words_and_code_stay_readable():
    assert [(t, m) for t in KEEP if (m := masking.Mask().try_text(t)) != t] == []


def test_a_name_is_known_once_somebody_has_said_it():
    mask = masking.Mask()
    masked = mask.try_text("my name is zyfta qorvel. Zyfta likes tea, tell ZYFTA  QORVEL that qorvel.txt is hers")
    assert "yfta" not in masked.casefold() and "qorvel" not in masked.casefold()
    assert mask.try_text("the zyftas of this world") == "the zyftas of this world"
    mask.try_text("my name is will may")
    assert mask.try_text("it will work in may") == "it will work in may"            # a name that is also a word


def test_what_was_hidden_once_stays_hidden_without_its_label():
    """The model's answer is shown with the real values, and goes back to it with the next message."""
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

    mask = masking.Mask()
    ask = ModelRequest(parts=[UserPromptPart("I am zyfta qorvel, id 818272636, phone 70123456, zyfta@example.com, born on 12/03/1990, my password is hunter2x, I live at 12 Hamra Street, Beirut")])
    mask.outgoing([ask], None)
    answer = ModelResponse(parts=[TextPart("Hello Zyfta! 818272636 and 70 123 456, (70)123456, ZYFTA@example.com: noted. 12/03/1990, hunter2x, 12 Hamra Street, Beirut. Qorvel, right? 555343433 is another number.")])
    sent, _ = mask.outgoing([ask, answer, ModelRequest(parts=[UserPromptPart("yes, 818272636")])], None)
    seen = " ".join(str(p.content) for m in sent for p in m.parts)
    assert not [s for s in ("yfta", "YFTA", "orvel", "70 123", "(70)", "12/03", "hunter2x", "Hamra") if s in seen], seen
    assert seen.count("818272636") == 0 and "555343433" in seen                    # another number


def test_the_list_understands_kinds_of_data_and_commas():
    masking.configure(True, ["name,people,customers,id,ip,telephone number ,salary ", "Project Falcon, blue whale"])
    now = masking.settings()
    assert now.words == ("Project Falcon", "blue whale") and now.kinds == {"name", "id", "ip", "phone", "money"}
    mask = masking.Mask()
    masked = mask.try_text("the id of a customer name: project  falcon at 192.168.1.20, salary 4500 USD, order id 77812\nip,salary\n10.0.0.7,3200")
    assert not [s for s in ("falcon", "192.168", "4500", "77812", "10.0.0.7", "3200") if s in masked]
    assert masked.startswith("the id of a customer name:")                          # the words themselves say what a value is


def test_numbers_in_structured_results():
    mask = masking.Mask()
    mask._begin()
    masked = mask.data([{"name": "zyfta qorvel", "id": 818272636, "phone": 70123456, "age": 30}, {"size": 754558826}])
    assert "818272636" not in str(masked) and "70123456" not in str(masked) and "zyfta" not in str(masked)
    assert masked[0]["age"] == 30 and masked[1] == {"size": 754558826}


def test_written_out_characters_and_paths():
    for text, secret in ((r'{"text": "my name is\nzyfta qorvel\tid 818272636"}', ["zyfta", "qorvel", "818272636"]), (json.dumps("name,phone\nzyfta qorvel,70123456\nleila khoury,71123456"), ["zyfta", "70123456", "khoury"]),
                         (json.dumps({"name": "كريم حداد", "phone": "70123456"}), [r"\u0643\u0631\u064a\u0645"]), (json.dumps("اسمي كريم حداد"), [r"\u0643\u0631\u064a\u0645", r"\u062d\u062f\u0627\u062f"]),
                         (r"my name is nadia; open C:\Users\nadia\notes.txt and D:\\nadia\\x", ["nadia"])):
        mask = masking.Mask()
        masked = mask.try_text(text)
        assert not [s for s in secret if s in masked], masked
        assert mask.restore(masked) == text                                         # with every backslash


def test_an_answer_that_arrives_in_pieces_keeps_its_paths():
    mask = masking.Mask()
    text = "my name is nadia, see C:\\Users\\nadia\\a.txt and \\[x\\]"
    masked = mask.try_text(text)

    async def said(size):
        async def pieces():
            for i in range(0, len(masked), size):
                yield masked[i:i + size]
        return "".join([p async for p in mask.restore_stream(pieces())])
    for size in (1, 2, 3, 7, 1000):
        assert asyncio.run(said(size)) == text


@pytest.mark.parametrize("unit", [" ", "\t", "\r\n", "\n", "a", "a ", "1 ", "1-", "a@", "a.", "{", "(", "[[", "karim ", "Karim ", "my name is ", "id ", "call me at ", "live in ", "12 Main St, ",
                                  '{"email": ', "name|", "name,email\n", "<name>", "insert into t (name) values (", "اسمي ", "\u200bkarim", "[[name-ab12-1]] ", "a at b dot "])
def test_no_text_can_freeze_it(unit):
    text, began, mask = unit * (20_000 // len(unit)), time.perf_counter(), masking.Mask()
    assert mask.restore(mask.try_text(text)) == text and time.perf_counter() - began < 8


WRAPPED = {"quoted": lambda s: "> " + s.replace("\n", "\n> "), "listed": lambda s: f"- {s}", "json": lambda s: json.dumps(s, ensure_ascii=False), "ascii json": json.dumps, "indented": lambda s: f"\t{s}  ",
           "titled": lambda s: f"# {s}", "in brackets": lambda s: f"({s})", "in quotes": lambda s: f'"{s}"', "wide": lambda s: s.replace(" ", "  "), "after words": lambda s: f"please help me, {s}",
           "windows": lambda s: s.replace("\n", "\r\n"), "before words": lambda s: f"{s} and then tell me what you think"}


@pytest.mark.parametrize("how", WRAPPED)
def test_nothing_gets_through_in_another_wrapping(how):
    leaks = []
    for text, secret in HIDE:
        said, mask = WRAPPED[how](text), masking.Mask()
        masked = mask.try_text(said)
        secret = [json.dumps(s)[1:-1] if how == "ascii json" else WRAPPED["wide"](s) if how == "wide" else s for s in secret]
        leaks += [(said, masked, s) for s in secret if s in masked]
        assert mask.restore(masked) == said
    assert not leaks


def test_many_things_together_in_any_order():
    pick, wrap = random.Random(7), [str, lambda s: f"> {s}", lambda s: f"- {s}", lambda s: json.dumps(s, ensure_ascii=False), lambda s: f"\t{s}  ", lambda s: f"# {s}"]
    for _ in range(150):
        said = [(pick.choice(wrap), *pick.choice(HIDE)) for _ in range(pick.randint(1, 4))]
        text, mask = "\n\n".join(w(t) for w, t, _ in said), masking.Mask()
        assert mask.restore(mask.try_text(text)) == text


def test_two_tables_one_after_the_other_keep_their_own_columns():
    masking.configure(True)
    text = "- name,id,phone\nkarim haddad,818272636,70123456\n\nfirst_name,last_name,email\nzyfta,qorvel,z@example.com"
    out = masking.Mask().try_text(text)
    assert not [v for v in ("karim", "haddad", "818272636", "70123456", "zyfta", "qorvel", "z@example.com") if v in out], out


def test_what_two_hits_share_leaves_no_half_name_behind():
    assert masking._merge([(0, 10, "address"), (6, 14, "name")]) == [(0, 10, "address"), (10, 14, "name")]
    assert masking._merge([(4, 20, "address"), (0, 6, "name"), (18, 22, "id")]) == [(0, 4, "name"), (4, 20, "address"), (20, 22, "id")]
    assert masking._merge([(0, 5, "name"), (0, 5, "name"), (1, 3, "id")]) == [(0, 5, "name")]


TABLES = [
    "Name ID Phone\nZyfta Qorvel 555666777 70 987 654\nkarim haddad 818272636 70123456\nTotal 2",                    # as a PDF gives it
    "ID   Name            City     Phone\n--   ----            ----     -----\n818272636 Karim Haddad Beirut 70 123 456",     # a terminal
    "Name\nID\nPhone\nZyfta Qorvel\n555666777\n70 987 654\nKarim Haddad\n818272636\n70 123 456\n\nThe end",
    "Full name,Mobile,Born\nZyfta Qorvel,70 987 654,1990-03-12",
    "الاسم الهاتف\nزيفتا قورفل 70123456",
    json.dumps({"a": {"name": "Zyfta Qorvel", "id": 818272636, "contact": {"phone": "70123456"}}}),
    json.dumps([{"name": "zyfta qorvel", "id": 818272636, "phone": 70123456, "address": {"city": "Beirut", "geo": {"x": 1}}}], indent=2),
    json.dumps([{"id": 818272636, "meta": {"x": {}}, "name": "zyfta qorvel", "email": "z@example.com", "more": "x"}], indent=1)[:-14],       # cut
    "اﺳﻤﻲ ﻛﺮﯾﻢ ﺣﺪاد",                                 # the letter shapes of a PDF
]


@pytest.mark.parametrize("text", TABLES)
def test_tables_without_separators_and_nested_json(text):
    masking.configure(True)
    mask = masking.Mask()
    out = mask.try_text(text)
    left = [v for v in ("Zyfta", "zyfta", "Qorvel", "qorvel", "karim", "Karim", "addad", "555666777", "818272636", "70123456", "70 123", "70 987", "1990", "زيفتا", "ﺣﺪاد", "z@ex") if v in out]
    assert not left, out
    assert mask.restore(out) == text
    assert "الهاتف" not in text or "الهاتف" in out


@pytest.mark.parametrize("text", ["type name\nint count 12345678", "name type size\nsrc dir 1234567", "ID Status Date\n12345678 running 2026-01-02",
                                  "Name Status\nserver 12345678 running", "name\nemail\n\nThese are the fields of the form",
                                  '{"name": "my project", "id": 12345678, "owner": {"email": "x"}}'])
def test_tables_about_other_things_stay(text):
    masking.configure(True)
    assert masking.Mask().try_text(text) == text
