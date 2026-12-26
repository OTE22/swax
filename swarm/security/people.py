"""Word lists for finding names in sentences (`said.py`). A name that is not here is still found after "my name is", a title,
a label or a table column. Everything is lower case, and Arabic is written without its vowel signs and with a plain alef."""

from __future__ import annotations

GIVEN = frozenset("""
aaron abbas abbass abdallah abdul abdulaziz abdullah abed abeer abigail abir abraham ada adam adel adil adnan adrian adriana agnes ahmad ahmed aida aicha
aisha aiden alaa alain alan albert alberto aldo alejandro alessandro alex alexa alexander alexandra alexandre alfred ali alia alice alicia alina alison
allen alma alya amal amani amanda amandine amelia amer amina amine amir amira amit amjad amr amy ana anas anastasia anders andre andrea andreas andrew
andrey angela angelica angelina anil anis anita anjali ann anna annabelle anne annette annie anthony antoine anton antonio anwar arash archie ariana arif arjun arnaud
arthur arun arwa asad ashley ashraf asma asmaa assaf astrid audrey aurelie ava avery aya ayah ayman ayse aziz aziza bader badr bahaa barbara bashar bashir
basel basem bassam bassem bassel beatrice beatriz belal bella ben benjamin benoit bernadette bernard bertrand beth bethany bilal bob boris boutros brandon brenda
brendan brian bridget bruno bryan bushra caleb camila camille carl carla carlos carmen carole carolina caroline catherine cathy cecile cedric celia
celine chadi chantal charbel charles charlie charlotte chen chloe chris christelle christina christine christophe christopher claire clara claudia
colette colin connor corinne craig cristina cynthia dalia damien dan dana daniel daniela danielle danny daoud darine dario david dave dean deborah deepak delphine
denis denise dennis derek diana diane didier diego dimitri dina dmitri dominique donald donna dora doris dorothy douglas dylan ebrahim edgar edith eduardo
edward edwin eileen elaine eleanor elena eli elia elias elie eliana elijah elina elise elizabeth ella ellen elliot elsa elsie emad eman emil emilie emily emir emma
emmanuel emre enrique eric erica erik erika erin ernest esraa essam esther ethan eugene eva evan eve evelyn fabien fabio fabrice fadel fadi fadia fahad fahd
faisal farah fares farid farida farouk fatema fatima fatma fawaz fawzi federico felix ferdinand fernando fidaa firas florence florian fouad fran frances
francesca francesco francis francisco francois francoise fred frederic frederick gabriel gabriela gabrielle galina gareth gary gavin genevieve geoffrey
george georges georgia gerald gerard ghada ghassan ghina gilbert gilles gina giorgio giovanni giulia gloria gonzalo gordon graham greg gregory greta guillaume
guillermo gustavo habib hadi hadeel hady hafez haidar haifa haitham hakim hala hamad hamed hamid hamza hana hanan hanane hani hannah hans haris harold harriet
harry harun haruto hasan hashem hassan hassane hatem haya haydar hazem heba hector heidi helen helena helene helga hend henri henry herbert hiba hicham hisham hoda houda howard hugo
hugues huda hussam hussein hussain ian ibrahim ibtissam ida igor ihab ilham imad iman imane imran ines ingrid ioana irene irina isaac isabel isabella
isabelle isaiah ismail issa issam ivan jaafar jaber jacob jacqueline jacques jad jada jaime jalal jamal james jamil jamila jana jane janet janice jared jasmine jason
javier jawad jean jeanne jeff jeffrey jenna jennifer jenny jeremy jerome jesse jessica jihad jihan jill jim jimmy joan joanna joao joe joel johan johanna john johnny jon
jonas jonathan jordi jorge jose joseph josephine joshua joud joyce juan judith judy julia julian juliana julie julien juliette julius jumana justine kamal
kamel kamil karam kareem karen karim karima karin karina karine karl karla kassem kate katherine kathleen kathryn kathy katia katie kavita kazem keith kelly ken kenneth kevin
khadija khaled khalid khalil kholoud khodr kim kimberly kinda klaus kristen kristina kumar kyle lama lamia lana lara larissa larry lars latifa laura lauren laurence laurent
layal layan layla lea leah leen leila leilani lena leo leon leonard leonardo leslie leticia levi liam lina linda lionel lisa liza loic lorenzo loubna louis louisa
louise lourdes loubna lubna luca lucas lucia lucie lucy luis luisa luka lukas luke luna lynn maan madeleine maha maher mahdi mahmoud mahmood mai maia majd majed majid malak malek malika manal
manar manon manuel mara marc marcel marcela marco marcos marcus margaret margarita maria mariam mariana marianne marie marielle marina mario marion marjorie marta martha martin
martina marvin marwa marwan mary maryam mateo mathieu mathilde matilda matteo matthew matthias maurice mauro maxime maya mazen megan mehdi mehmet mei melanie melissa michael michel
michele michelle miguel mike mikhail milad milan milena mina mira miral mireille miriam mitchell mohamad mohamed mohammad mohammed mohsen mona monica monique moussa mousa muhammad mounir mourad moustafa
munir murat musa mustafa mustapha nabil nabila nada nadeem nader nadia nadim nadine naim naima najat naji najib najwa nancy naomi nasser natalia natalie natasha
nathalie nathan nathaniel nawal nayla neha neil nesrine nicholas nick nicolas nicole nidal nigel nihad nikita nikolai nina nizar noah noel noha noor nora nour noura nouran
odette olga oliver olivia olivier omar omer oscar osama oussama othman ousmane pablo pamela paola paolo pascal pascale patricia patrick paul paula pauline pavel pedro penelope peter
petra philip philippe phillip phoebe pierre pilar priya qasim rabab rabih rachel rachid rafael rafic rafik raghad rahaf rahim rahul raja rajesh rakan ralph rama ramadan rami ramiro ramona
ramy ramzi rana randa rania raphael raquel rasha rashid raul rawan raya raymond rayan rayyan rebecca reem regina reham rene renee riad ricardo richard rima rita robert roberta roberto robin rodrigo roger rola roland
romain roman ronald ronan rosa rosalie rosario rosemary rouba roula roy rudolf rudy ruba rula ruth ryan saad saba sabine sabrina sadia saeed safa safaa sahar said saif sakura salah salam saleh salem
salim salma salman salwa sam samantha samar sameer samer sami samia samir samira samuel sana sandra sandrine sandy sanjay santiago sara sarah saud sawsan scott sean sebastian selim selma serena serge sergei sergio
shadi shaimaa shane shannon sharif sharon sheila shereen sherif shirin sidney sigrid silvia simon simona simone siham sofia sofie soha sohail solange sonia sophia sophie souad soraya stefan stefania stefano stella
stephane stephanie stephen steve steven stewart stuart suha suhail sultan sunita susan susanna suzanne sven sylvain sylvia sylvie tala talal tamara tamer tania tanya tarek tareq tariq tatiana ted teresa thaer
theo theodore theresa therese thierry thomas tiffany tim timothy tina tobias todd tom tomas tommy toni tony tracy trevor tyler umar ursula valentina valerie vanessa vera veronica
veronique vicky victor victoria vijay vincent vivian vladimir waad wael wafa wafaa wahid walid walter wanda warda wasim wassim waseem wendy wesley wiam wilfred william willem wissam xavier yahya
yan yara yaser yasmin yasmina yasmine yasser yassin yassine yazan yolande youmna yousef youssef yusuf yuki yves yvette yvonne zachary zahra zahraa zaid zain zaina zainab zakaria zaki zara zayd zayn zeina zeinab ziad zoe zuhair
كريم حسن حسين علي محمد احمد محمود مصطفى خالد عمر عثمان يوسف ابراهيم اسماعيل عبدالله عبدالرحمن عبدالعزيز سعيد سعد سعود فهد فيصل سلمان سلطان ناصر نصر طارق زياد رامي سامي سمير منير بشير نبيل جميل كمال جمال طلال بلال هلال
عباس جعفر حيدر مهدي هادي رضا كاظم صادق باقر موسى عيسى داود سليمان يحيى زكريا ياسين ياسر وليد وائل وسام وسيم هشام هيثم همام حسام عصام عماد فؤاد جواد مراد زيد يزيد ايمن انس اوس اياد اياس رائد ماهر
ماجد حامد راشد رشيد ربيع شادي فادي غسان مروان عدنان رمضان شعبان جورج الياس ايلي طوني بيار جوزيف مارون شربل انطوان ميشال نقولا بطرس بولس فاطمة عائشة خديجة مريم زينب رقية سكينة حوراء زهراء ليلى لينا
لمى لميس ريما ريم رنا رانيا رندة سارة سلمى سلوى سميرة سمر سحر سهام سعاد هدى هند هبة هناء هالة منى مها ميساء ميرا مايا نور نورا نورة نادين نادية ندى نجوى نوال دينا دانا دلال ديما غادة عبير امل امال اماني اسماء اسراء
ايمان الاء اية ايات جنى جومانا حنان حلا حلى حياة يارا ياسمين وفاء ولاء شيماء صفاء صباح ضحى
""".split())

# Family names, for a first name in small letters beside one of them.
FAMILY = frozenset("""
abbas abbass abdallah ali hassan hussein ahmad salem saeed nour abboud abdo abi abou aboud akiki amin aoun assaad atallah atiyeh awad ayoub azar aziz badawi baroud basbous bassil berri bitar boustani chahine chamoun daher dagher daou darwish dib diab eid fakhoury fakih farah fares farhat farran fawaz
fayad frangieh gemayel ghanem ghosn haddad haidar hajj hamade hamdan hammoud harb harfouche hariri hashem hassoun hayek hijazi hobeika ibrahim issa itani jaber jabbour kanaan karam karami kassab kassem khalil khatib khoury kobeissi
maalouf mansour matar merhi mikati moawad moussa mroueh mughniyeh nahas najjar nakhle nasr nasrallah nassar nasser nehme noun obeid osman rahal rahme rizk saab saad saade saadeh saba sabbagh safa salameh salamé saleh saliba salloum sarkis sayegh
sfeir shaheen shami sharif sleiman srour tabet tawil tueni yaacoub youssef yassine zein zeidan zoghbi alami masri zoabi otaibi ghamdi harbi qahtani dosari shammari zahrani mutairi
smith johnson williams jones garcia miller davis rodriguez martinez hernandez lopez gonzalez wilson anderson thomas taylor moore jackson martin lee perez thompson harris sanchez clark ramirez lewis robinson
walker allen wright scott torres nguyen adams nelson baker campbell mitchell carter roberts gomez phillips evans turner diaz parker cruz edwards collins reyes stewart morris morales murphy cook rogers gutierrez ortiz morgan cooper peterson bailey
kelly howard ramos cox ward richardson watson brooks chavez wood bennett gray mendoza ruiz hughes price alvarez castillo sanders patel myers ross foster jimenez powell jenkins perry russell sullivan bell coleman butler henderson barnes fisher vasquez simmons
murray ford hamilton graham wallace dupont durand dubois moreau laurent simon michel lefebvre leroy roux bertrand fournier girard bonnet lambert fontaine rousseau muller schmidt schneider fischer weber meyer wagner becker schulz hoffmann koch bauer richter
klein wolf rossi russo ferrari esposito bianchi romano colombo ricci silva santos oliveira souza costa pereira kumar singh sharma gupta khan ahmed hussain malik iqbal sheikh chaudhry kaya demir yilmaz celik sahin ivanov petrov smirnov popov tanaka suzuki sato
takahashi watanabe yamamoto kim park choi wang li zhang liu chen yang huang zhao wu zhou
""".split())

FAMILY_AR = frozenset("""
خوري الخوري حداد الحداد خليل نصار حمود عواد حرب نصر الدين نجار النجار شاهين منصور مراد غانم سلامة سلامه صالح سالم حمدان حيدر جابر عيد فرح فرحات قاسم كرم كنعان مرعي مطر معلوف ناصيف نحاس ياسين يونس زين زيدان عبود ابو بو الحاج الحريري
حريري الاحمد المحمد العلي الحسن الحسين الشامي المصري السيد الشيخ القحطاني الغامدي الزهراني العتيبي الحربي الدوسري الشمري المطيري بيطار سركيس طويل عساف عطية فارس فخري قباني بدوي درويش ذياب رحال رزق سرور شعيب صفير عازار فقيه مكي هاشم وهبي
""".split())
MAYBE_AR = frozenset("علي حسن جميل سعيد امل صباح نور سلمان كمال ايمان وفاء صادق هادي راشد حياة مراد جمال هدى رضا نصر سعد كريم زين فرح سلوى منى هناء صفاء ولاء حلا دلال اماني بشير ربيع هلال رمضان شعبان امال ايات اية اسراء حلى جنى سحر سمر ندى سهام عبير حنان".split())

# Words that are no name by themselves, even where a name could stand. Some are names too; those need more proof.
COMMON = frozenset("""
a able about above according across actually add added adding adds admin after again against ago agent agreed all allowed almost alone along already also although always am an and android angry another answer any anybody anymore anyone anything api app apple
application apply applying april are area around arrived art as ask asked asking asks at august author authorized available aware away awesome azure back backend bad bank based be because become been before beginner behind being below best better between big bill birthday bit black blocked blue
both boss bot bored branch bring broken brother brown browser bug bugs build building builds business busy but buy buying by cache call called calling calls came can cannot car careful case cat chance change changed changes changing charge chase check checked checking checks chief choose choosing city class
clean clear clearly click client clients close closed code coding cold color com come comes comfortable coming command commit common company compiling computer concerned config configuring confused confusing connect connected connecting contact container convinced copy correct corrected could country course
create created creating css csv currently curious customer customers cut dad data database date dawn day days dead deal dealing dear debug debugging december default definitely delete deleted deleting delivered dependency deploy deploying described design designer dev developer developing device did different difficult dir
directory disabled disappointed display do docker docs doctor document does doing dollar don done door down download downloading drive due during each early easy edit editing editor either else email employee empty enable enabled end engineer english enough enter entire error errors etc ever every everybody everyone
everything exactly example excel excited expected expecting expert experienced expired export extra facing fail failed failing fails failure fair faith false family fan far fast father february feel feeling few field figure file files fill final finally find finding fine finish finished finishing first fix
fixed fixing flutter folder following follows for forest forget forgot form format found free french friday friend friends from front frontend full fully function further game gave general generated get gets getting git github give given giving glad go god goes going gone good google got grace grant grateful great
green group guess guest guide guy had half happy hard has have having he head hear heard hello help helped helper helping her here hers hey hi hidden high him himself his hit hold holding home honest hope hoping host hot hour house how however html human hungry i id idea if ill image import important impossible
in inactive incorrect information input inside install installed installing instead int integer interested into invalid invoice ios is issue it item its itself january java javascript job join joined json july june jupyter just keep keeping kept key kind king know known kotlin lane language laptop laravel large last late
later latest law lead learn learning least leave leaving left less let level library light like likes limit line linked linkedin linux list little live lives living load loading local locked logged login logs long longer look looking looks lost lot love low lucky lunch mac machine made mail main make
makes making man manager many march mark markdown master match matter max may maybe me mean means meet meeting member merge message met method middle might mine minute miss missing mistaken mobile model models module moment monday money month more morning most mother move moved moving mr mrs ms much music must my
myself name named names native near nearly necessary need needed needs neither never new news next nginx nice night no nobody node none nor normal not note nothing notice november now npm null number object october of off office often ok okay old on once one online only open opened opening operating option or
order original other others our out outside over overwhelmed own owner package page paid paris part parts pass password past patient pause pay paying people perfect person personal phone php piece pin place plan planning platform play please pleased plugin point port positive possible postgres power prefer prepared present pretty preview price
print private probably problem process product production program programmer project prompt proud public pull push put python query question quick quickly quite quotes rather react read reading ready real really reason receive received recently record red redis refactoring reference regarding related release remember remote remove removed removing rename reply report
repo request required reset resolved response rest result results return returns review reviewing rich right river rose round row rows ruby run running runs rust sad safe said salary same saturday save saved saving saw say saying says scared schema school screen script search second secret security see seeing seem seems
seen select self sell send sending sends senior sent sentence september server service session set setting settings setup several shall share she ship short should show shown shows sick side sign signed similar simple since single sir sister sit site size sky slow small so software solution some somebody somehow someone something sometimes son
soon sorry sort source spam speak speaking special spelled spring sql stack standard start started starting starts state states status stay step still stone stop stopped store street string struggling stuck student studying stupid submit subject such suggest summer sunday support supposed sure surprised swax swift switch sydney
system table tag take taken takes taking talk talking task team tell telling test tested testing tests text than thank thankful thanks that the their them themselves then there these they thing things think thinking third this those though three through thursday ticket time times tired to today together token told tomorrow tonight too
took tool tools top total totally trace train translate trap tried trouble true truly trust try trying tuesday turn turned twice two type types typing ubuntu unable unclear under understand understanding undefined united unknown unless unset until unsure up update updated updating upload upload uploading upset url us use used useful user username users uses
using usually valid value values variable vendor verified version very via video view visit visual vscode wait waiting wake want wanted wants warning was watch watching way we weak web website wednesday week weird welcome well went were what whatever when where whether which while white who whoever whole whom whose why wife will willing win windows
wish with within without won wonder wondering word words work worked worker working works world worried worse worst would write writing written wrong wrote xcode xml yaml year years yellow yes yesterday yet you young your yours yourself zero
appear appears applied assume attached attend attribute begin begins behave belong belongs block body book born bound break breaks button calculate capital career carry catch cause certain certainly character charge chat child children christian christmas claim cloud collect combine compare complete completely component compute concat condition
confirm consider constant contain contains content context continue control convert cost count crash crashes current custom daily damn dark dashboard debian define defined delay demo depends destroy detail details detect determine difference direct discount discuss divide double draw drop duplicate easily education effect element embed encode engine ensure
entry environment equal evaluate event exact except execute exist exists exit expand explain explicit explore expression extend extension extract factor feature fetch filter fit fix flag flat float focus font force framework frequency future gateway generate global goal gold grid group grow handle happen happened happens header health heavy height
hexagon hide highlight history hook horizontal huge icon ignore implement include included includes increase index individual infinite initialize inline insert inspect instance instruction interface internal internet investigate invite join journal junior kernel keyword kill label labels last launch layer layout legacy length license link lint
listed listen locale location lock logic logo loop lower magic manual map mask masking media memory menu metal method metrics migrate minor mode modify monitor mount multiple mutable namespace negative nested network notebook nothing notification offset ongoing operation optimize optional output override parallel param parameter parent parse patch path pattern
pending perform permission pipeline pixel pointer policy popular position post prefix prepare primary printer priority profile progress property provide provider proxy publish purchase purple quality queue random range rate raw reach redirect reduce refresh regex register reject relative reload render repeat replace repository reproduce resource restart restore
retry reverse revert role root route router rule sample sandbox scale schedule scope scroll section selected sequence serial shape shell shift signature simulate sleep slide smart snippet socket solve soon space span specific split square stable stage startup static storage strategy stream strict structure studio style success sum summary
super suspend sync syntax tab target template temporary terminal theme thread throw timeout title toggle topic track transaction transfer transform tree trigger truncate tutorial undo union unique unit universal unlock unused upper upgrade usage utility validate vector verify virtual visible volume vulnerability warn width window workflow workspace wrap
gonna wanna lemme gotta kinda sorta super newbie noob dev backend fullstack freelance junior senior behind stuck lost broke bored curious happy trying hoping yes yeah nope ur u r plz pls thx btw asap lol omg pytest numpy pandas django flask fastapi pydantic typescript nodejs mysql mongodb kubernetes aws gcp ai ml llm gpt
developer allergic annoyed bilingual blind broke certified colorblind deaf diabetic divorced employed engaged fluent freelancer homeless lebanese married muslim pregnant remote retired self-employed single unemployed vegan vegetarian american arab arabic asian british canadian chinese dutch egyptian european german greek indian italian japanese jewish korean
mexican polish portuguese russian saudi spanish swedish swiss syrian turkish ukrainian hers seriously literally obviously kindly basically honestly simply really truly
amber angel april art ash august autumn bill brook buck chance chase christian chip clay cliff crystal curt dale dawn don drew duke earl ernest faith flora forest frank gay gene ginger glen grace grant hazel heath hope hunter iris ivy jack jade jasper jay jewel jordan
joy june lance lane lily major mark mason max may melody mercy miles misty nick olive opal pat patience pearl penny pierce poppy ray reed rich rob robin rock rocky rose ruby rusty savannah skip sky skip stone sue summer sunny tab terry trace tucker violet wade
will woody je tu il elle nous vous est suis et ou le la les un une des du de pas ne très tres fatigue fatigué pour avec dans sur mon ma mes votre bien mal content désolé perdu nouveau
""".split())

ARABIC_STOP = frozenset("""
الهاتف الجوال الموبايل الهوية العنوان الراتب المدينة البريد العمر التاريخ
غير موجود من في على عن الى الي انا انت هو هي نحن هم هذا هذه ذلك و او ثم لكن اعمل اعيش اسكن ساكن تعبان جدا مش لا لم لن ما ماذا كيف متى اين لماذا رقمي رقم هاتفي هاتف عنواني عنوان بريدي ايميلي عمري هويتي ارجو اريد بدي عايز ممكن مهم صحيح خطا مكتوب
يظهر هنا هناك مع كل بعض ابحث احتاج عندي لدي مهندس طالب طبيب مبرمج مطور جديد سعيد_ حزين مريض مستعد متاكد اسف شكرا مرحبا كان كانت يكون قد سوف الان اليوم غدا امس
""".split())
