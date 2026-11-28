import {selectExperienceCandidate} from './companion_experience.mjs';

const QUOTED=/[“‘「『"'][^”’」』"']{1,500}[”’」』"']/gu;
const POLITE_TAIL=/[,，、]?\s*(?:好(?:吗)?|可以吗|行吗|好不好)\s*[?？]?\s*$/u;
const QUESTION=/[?？]|(?:为什么|怎么|什么|哪一个|是不是|能不能|可不可以|(?:吗|呢)\s*$)/u;
const EPHEMERAL_REACTION=/(?:这张|这幅|这段|这次|刚才|刚刚|今天|此刻|现在).{0,12}(?:喜欢|开心|高兴|难过|生气|讨厌|烦|累)|(?:喜欢|开心|高兴|难过|生气|讨厌|烦|累).{0,12}(?:这张|这幅|这段|这次|刚才|刚刚|今天|此刻)/u;
const EXPLANATION=/\S.{5,}(?:是指|意味着|说明|表明|区别在于|关键是|主要因为|主要由|取决于|可以理解为|的意思是|是因为|由于|因为|所以|比如|例如|不是.{0,24}而是).{2,}/u;
const DIRECT_SIGNAL=/(?:以后|每次|平时|固定|请|我(?:更|最|比较)?喜欢|我希望|我决定|先看图|直接说结论|就好|随便聊|轻松聊|自然聊)/u;
const REPORT_PREFIX=/^\s*(?:据)?([\p{Script=Han}A-Za-z0-9]{1,12}?)(?:跟我说|告诉我|提到|说过|说|表示)\s*/u;
const HYPOTHETICAL=/(?:假如|假设|如果|我没说过|其实.{0,12}没)/u;

function withoutQuotedSegments(value){
  const parts=[];let cursor=0;
  for(const match of value.matchAll(QUOTED)){
    const start=match.index??0;
    if(start>cursor)parts.push(value.slice(cursor,start));
    cursor=start+match[0].length;
  }
  if(cursor<value.length)parts.push(value.slice(cursor));
  return parts;
}

function splitSentences(value){
  const pairs=new Map([['“','”'],['‘','’'],['「','」'],['『','』'],['"','"']]);
  const result=[];let start=0,close=null;
  for(let index=0;index<value.length;index++){
    const char=value[index];
    if(close){if(char===close)close=null;continue;}
    if(pairs.has(char)){close=pairs.get(char);continue;}
    if('。！？?!\n'.includes(char)){
      result.push(value.slice(start,index+1));start=index+1;
    }
  }
  if(start<value.length)result.push(value.slice(start));
  return result;
}

function conditionFor(text){
  const prefix=/^(.{2,30}?(?:的时候|时|情况下|场景下))[，,]\s*/u.exec(text);
  return prefix?.[1]??null;
}

function isDirectLearning(text,source){
  if(!text||QUESTION.test(text)||EPHEMERAL_REACTION.test(text)||HYPOTHETICAL.test(text))return false;
  return DIRECT_SIGNAL.test(text)||EXPLANATION.test(text)||selectExperienceCandidate({...source,facts:text})!==null;
}

function sentenceSpans(source){
  const spans=[];
  for(const sentence of splitSentences(source.facts)){
    const tail=POLITE_TAIL.exec(sentence);
    const body=tail?sentence.slice(0,tail.index).trimEnd():sentence;
    if(!body.trim())continue;
    const hasQuotedText=QUOTED.test(body);
    QUOTED.lastIndex=0;
    const reported=hasQuotedText?null:REPORT_PREFIX.exec(body);
    if(reported){
      const text=body.trim();
      if(text.length>=8&&!QUESTION.test(text)&&!HYPOTHETICAL.test(text)){
        const condition=conditionFor(text);
        spans.push({text,attribution:'reported',speaker:reported[1],...(condition?{condition}:{})});
      }
      continue;
    }
    for(const part of withoutQuotedSegments(body)){
      const text=part.trim();
      if(!isDirectLearning(text,source))continue;
      const condition=conditionFor(text);
      spans.push({text,attribution:'direct',...(condition?{condition}:{})});
    }
  }
  return spans;
}

/** Return exact, attributed spans that may support durable chat candidates. */
export function eligibleChatLearningSources(sources){
  if(!Array.isArray(sources))return [];
  const result=[];
  for(const source of sources){
    if(!source||source.event_kind!=='chat'||source.outcome!=='accepted'||typeof source.facts!=='string')continue;
    const learning_spans=sentenceSpans(source);
    if(!learning_spans.length)continue;
    const kinds=new Set(learning_spans.map(span=>span.attribution));
    result.push({...source,learning_spans,
      attribution:kinds.size>1?'mixed':learning_spans[0].attribution});
  }
  return result;
}
