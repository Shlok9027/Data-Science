from dotenv import load_dotenv
load_dotenv()

from langchain_groq import ChatGroq
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.output_parsers import StrOutputParser




# 1. Prompt Template

prompt = ChatPromptTemplate.from_template(
    "Explain {topic} in simple words"
)

#  2. model 


model = ChatGroq(model="openai/gpt-oss-120b")
# 3. output parser

parser = StrOutputParser()


chain = prompt | model | parser

result = chain.invoke({"quantum computing"})

print(result)
                    

